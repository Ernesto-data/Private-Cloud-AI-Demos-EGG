"""Paso 3d: pantalla de prueba del contexto (ingesta, chunks, embeddings, busqueda).

Pagina aparte en /contexto. Flujo:
  1. Subes uno o varios archivos (PDF, Word, TXT, MD) y/o pegas texto.
  2. La app los lee, los parte en chunks y calcula los embeddings.
  3. Escribes una pregunta y ves los chunks mas parecidos, con puntaje y pagina.

El indice vive en memoria, por sesion. Se guardan las ultimas MAX_SESSIONS;
la persistencia de verdad llega en el paso 7.
"""
import tempfile
import time
import uuid
from collections import OrderedDict
from pathlib import Path

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse

from .chunk import chunk_parsed
from .diagnostics import explain_error
from .index import VectorIndex
from .ingest import Parsed, Piece, read_file

MAX_FILE_MB = 30
MAX_BYTES = MAX_FILE_MB * 1024 * 1024
MAX_SESSIONS = 8
# Si el mejor resultado no llega a este puntaje, lo mas probable es que el
# contexto no hable de la pregunta. Medido con BGE-M3: temas sin relacion ~0.31,
# respuestas reales 0.55 a 0.67 (en espanol sobre un texto en ingles, ~0.07 menos).
NO_MATCH_BELOW = 0.40

SESSIONS: "OrderedDict[str, VectorIndex]" = OrderedDict()


# ---------------------------------------------------------------- logica sin web

def load_sources(files: list, pasted: str):
    """files: lista de (nombre, bytes). Regresa (lista de Parsed, lista de errores)."""
    parsed_list, errors = [], []
    for name, data in files:
        safe = Path(name).name or "archivo"
        if len(data) > MAX_BYTES:
            errors.append({"name": safe, "error": "Pesa mas de %d MB." % MAX_FILE_MB})
            continue
        suffix = Path(safe).suffix.lower()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / ("archivo" + suffix)
                path.write_bytes(data)
                parsed = read_file(path)
            parsed.name = safe
        except Exception as exc:
            errors.append({"name": safe, "error": "%s: %s" % (type(exc).__name__, str(exc)[:200])})
            continue
        if not parsed.pieces:
            errors.append({"name": safe, "error": "No se encontro texto. Si es un PDF escaneado, necesita OCR."})
            continue
        parsed_list.append(parsed)
    if pasted and pasted.strip():
        parsed_list.append(Parsed(name="Texto pegado", pieces=[Piece("texto pegado", pasted.strip())]))
    return parsed_list, errors


def build_index(parsed_list: list, embed):
    """Parte todo en chunks, calcula embeddings. Regresa (indice, resumen por archivo)."""
    chunks, summary = [], []
    for p in parsed_list:
        cs = chunk_parsed(p)
        summary.append({"name": p.name, "pieces": len(p.pieces), "chars": p.chars,
                        "chunks": len(cs), "notes": p.notes})
        chunks.extend(cs)
    for i, c in enumerate(chunks):  # ids unicos entre todos los archivos
        c.id = i
    return VectorIndex.build(chunks, embed), summary


def hit_rows(hits: list) -> list:
    """Datos listos para pintar. La barra va de 0.20 (vacia) a 0.70 (llena)."""
    rows = []
    for h in hits:
        pct = int(max(0.0, min(1.0, (h.score - 0.2) / 0.5)) * 100)
        rows.append({"score": h.score, "pct": pct, "where": h.chunk.where,
                     "source": h.chunk.source, "id": h.chunk.id, "text": h.chunk.text})
    return rows


def _remember(index: VectorIndex) -> str:
    sid = uuid.uuid4().hex[:12]
    SESSIONS[sid] = index
    while len(SESSIONS) > MAX_SESSIONS:
        SESSIONS.popitem(last=False)
    return sid


# ---------------------------------------------------------------- rutas

def make_router(templates, clients, settings) -> APIRouter:
    router = APIRouter()

    @router.get("/contexto", response_class=HTMLResponse)
    def page(request: Request):
        return templates.TemplateResponse(request, "contexto.html", {"missing": settings.missing})

    # Rutas "def" y no "async def", igual que en main.py: el cliente de openai bloquea.
    @router.post("/contexto/subir", response_class=HTMLResponse)
    def upload(request: Request, files: list[UploadFile] = File(default=[]), pasted: str = Form("")):
        ctx = {"ok": False, "error": "", "hint": "", "errors": []}
        if clients is None:
            ctx["error"] = "Faltan variables de entorno: " + ", ".join(settings.missing)
            return templates.TemplateResponse(request, "_contexto_panel.html", ctx)
        raw = [(f.filename, f.file.read(MAX_BYTES + 1)) for f in files if f.filename]
        parsed_list, errors = load_sources(raw, pasted)
        ctx["errors"] = errors
        if not parsed_list:
            ctx["error"] = "No hay texto que procesar. Sube un archivo o pega texto."
            return templates.TemplateResponse(request, "_contexto_panel.html", ctx)
        try:
            index, summary = build_index(parsed_list, clients.embed)
        except Exception as exc:
            ctx["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:400])
            ctx["hint"] = explain_error(exc)
            return templates.TemplateResponse(request, "_contexto_panel.html", ctx)
        ctx.update(ok=True, sid=_remember(index), summary=summary, n_chunks=len(index.chunks),
                   dims=int(index.vectors.shape[1]), seconds=index.seconds,
                   total_chars=sum(s["chars"] for s in summary))
        return templates.TemplateResponse(request, "_contexto_panel.html", ctx)

    @router.post("/contexto/buscar", response_class=HTMLResponse)
    def search(request: Request, sid: str = Form(""), question: str = Form(""), k: int = Form(5)):
        ctx = {"error": "", "hint": "", "hits": []}
        index = SESSIONS.get(sid)
        if index is None:
            ctx["error"] = "La sesion ya no existe. Vuelve a subir los archivos."
        elif not question.strip():
            ctx["error"] = "Escribe una pregunta."
        else:
            try:
                t0 = time.perf_counter()
                hits = index.search(question.strip(), k=max(1, min(int(k), 12)))
                ctx.update(hits=hit_rows(hits), question=question.strip(),
                           seconds=time.perf_counter() - t0, best=hits[0].score,
                           no_match=hits[0].score < NO_MATCH_BELOW, floor=NO_MATCH_BELOW)
            except Exception as exc:
                ctx["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:400])
                ctx["hint"] = explain_error(exc)
        return templates.TemplateResponse(request, "_contexto_hits.html", ctx)

    return router
