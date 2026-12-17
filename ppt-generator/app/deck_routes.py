"""Paso 6, pantalla 3: llenar cada diapositiva (4c), armar el PPTX (5) y descargarlo.

El llenado son N llamadas al LLM (una por diapositiva) y tarda. Corre en un hilo aparte y la pagina
pregunta cada 2 segundos como va (HTMX), asi se ve el avance sin dejar una peticion abierta minutos.

Rutas:
  POST /esquema/<id>/construir    arranca el llenado y el armado (si ya hay uno corriendo, solo muestra el avance)
  GET  /esquema/<id>/progreso     el avance; se repite solo mientras corre
  GET  /descargar/<id>            baja el .pptx terminado
"""
import copy
import dataclasses
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse

from . import fill as F
from . import history, storage
from . import templates as tpl
from .build import BuildError, build_deck

# Los .pptx recien armados se dejan aqui solo para descargarlos (storage.py decide la carpeta).
OUT_DIR = storage.OUT_DIR
WORKERS = max(1, int(os.getenv("FILL_WORKERS", "3")))      # llamadas al LLM en paralelo
MAX_RETRIES = 2
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
ROLE_META, ROLE_CONTACT = "portada", "cierre"


@dataclass
class Job:
    id: str
    rows: list                      # una por diapositiva: index, layout, purpose, state, problems, warnings
    status: str = "running"         # running | done | error
    started: float = field(default_factory=time.time)
    finished: float = 0.0
    path: str = ""
    filename: str = ""
    error: str = ""
    build_warnings: list = field(default_factory=list)
    record: str = "pending"         # la ficha del historial: pending | saved | error | none
    record_error: str = ""


def file_name(title: str) -> str:
    """Nombre seguro para descargar: solo letras, numeros, espacios y . _ -"""
    base = re.sub(r"\s+", " ", re.sub(r"[^\w .-]", "", title or "", flags=re.UNICODE)).strip(" .-_")
    return (base[:80] or "presentacion") + ".pptx"


def apply_presenter(slides: list, by_name: dict, presentador: str, fecha: str):
    """Portada y cierre llevan los datos que escribio la persona, no lo que invente el modelo."""
    for s in slides:
        m = by_name.get(s.layout)
        if not m:
            continue
        if m["role"] == ROLE_META and "meta" in m["slots"]:
            s.content["meta"] = ", ".join(x for x in (presentador, fecha) if x)
        elif m["role"] == ROLE_CONTACT and "contact" in m["slots"]:
            s.content["contact"] = presentador


def row_state(fs) -> str:
    if not fs.ok:
        return "bad"
    return "warn" if fs.warnings else "ok"


def run_job(job: Job, draft, template, menu: list, chat, window_tokens: int, slides: list, deck_title: str, brief):
    """Cuerpo del hilo. Nunca lanza: cualquier falla queda en job.error."""
    try:
        by_name = {m["layout"]: m for m in menu}
        state = {"mode": "json_schema"}
        results = {}

        def one(slide):
            row = job.rows[slide.index - 1]
            row["state"] = "running"
            try:
                fs = F.fill_slide(brief, deck_title, slides, slide, draft.gathered, chat, by_name, MAX_RETRIES, state, window_tokens)
            except Exception as exc:       # fill_slide ya atrapa los errores del LLM; esto es por si pasa algo raro
                fs = F.FilledSlide(index=slide.index, layout=slide.layout, purpose=slide.purpose, sources=list(slide.sources),
                                   problems=["Error inesperado: %s: %s" % (type(exc).__name__, str(exc)[:200])])
            row.update(problems=fs.problems, warnings=fs.warnings, state=row_state(fs))
            results[slide.index] = fs

        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            list(pool.map(one, slides))
        filled = [results[s.index] for s in slides]
        if not any(f.content for f in filled):
            first = next((p for f in filled for p in f.problems), "el modelo no respondio")
            raise RuntimeError("Ninguna diapositiva se pudo llenar. " + first)
        apply_presenter(filled, by_name, draft.presentador, draft.fecha)
        labels = {sid: "%s | %s" % (p.source, p.where) for sid, p in (draft.gathered.by_id if draft.gathered else {}).items()}
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        path = OUT_DIR / ("%s-%s.pptx" % (draft.id, job.id))
        rep = build_deck(template.dir, deck_title, filled, path, labels)
        job.path, job.filename, job.build_warnings = rep.path, file_name(deck_title), rep.warnings
        job.status, job.finished = "done", time.time()      # ya se puede descargar; lo del historial sigue
    except (BuildError, tpl.TemplateError, RuntimeError) as exc:
        job.status, job.error, job.record = "error", str(exc), "none"
    except Exception as exc:
        job.status, job.error, job.record = "error", "%s: %s" % (type(exc).__name__, str(exc)[:300]), "none"
    finally:
        job.finished = job.finished or time.time()
    if job.status == "done":
        save_record(job, draft, template, filled, deck_title, slides, brief, chat)


def save_record(job: Job, draft, template, filled: list, deck_title: str, slides: list, brief, chat):
    """Resumen con el LLM y ficha en el historial. Si algo falla, la presentacion ya esta lista: solo se avisa."""
    summary, summary_error = "", ""
    try:
        summary = history.summarize(brief, deck_title, filled, chat)
    except Exception as exc:
        summary_error = "%s: %s" % (type(exc).__name__, str(exc)[:200])
    try:
        rec = history.make_record(draft, template.name, deck_title, slides, job.rows, job.finished - job.started,
                                  summary, summary_error)
        history.save(rec)
        job.record = "saved"
    except Exception as exc:         # volumen de solo lectura, sin permisos, disco lleno...
        job.record, job.record_error = "error", "%s: %s" % (type(exc).__name__, str(exc)[:200])


def drop_job(draft):
    """Quita el avance y el archivo del llenado anterior (el esquema cambio, ya no corresponde)."""
    job = getattr(draft, "job", None)
    draft.job = None
    if job is not None and job.path:
        try:
            Path(job.path).unlink()
        except OSError:
            pass


def deck_ctx(draft, error: str = "") -> dict:
    job = draft.job
    ctx = {"draft": draft.id, "job": job, "error": error, "polling": False}
    if job is None:
        return ctx
    total = len(job.rows)
    done = sum(1 for r in job.rows if r["state"] in ("ok", "warn", "bad"))
    notes = [("Diapositiva %d" % r["index"], w) for r in job.rows for w in r["warnings"]]
    bad = [("Diapositiva %d" % r["index"], p) for r in job.rows for p in r["problems"]]
    ctx.update(total=total, done=done, pct=int(100 * done / total) if total else 0,
               polling=job.status == "running" or (job.status == "done" and job.record == "pending"),
               elapsed=int((job.finished or time.time()) - job.started),
               n_ok=sum(1 for r in job.rows if r["state"] == "ok"), n_warn=sum(1 for r in job.rows if r["state"] == "warn"),
               n_bad=sum(1 for r in job.rows if r["state"] == "bad"), notes=notes, bad=bad,
               build_warnings=job.build_warnings)
    return ctx


def make_router(templates, clients, settings, get_draft) -> APIRouter:
    router = APIRouter()

    def show(request, draft, error=""):
        return templates.TemplateResponse(request, "_deck_progreso.html", deck_ctx(draft, error))

    @router.post("/esquema/{draft_id}/construir", response_class=HTMLResponse)
    def build(request: Request, draft_id: str):
        draft = get_draft(draft_id)
        if draft is None:
            return templates.TemplateResponse(request, "_deck_progreso.html",
                                              {"draft": draft_id, "job": None, "polling": False,
                                               "error": "El borrador ya no está en memoria. Vuelve a /crear y dale Preparar."})
        if draft.job is not None and (draft.job.status == "running" or draft.job.record == "pending"):
            return show(request, draft)
        if draft.outline is None or not draft.outline.ok or not draft.outline.slides:
            return show(request, draft, "Primero necesitas un esquema válido.")
        if clients is None:
            return show(request, draft, "Faltan variables de entorno: " + ", ".join(settings.missing))
        try:
            t = tpl.get(draft.template_id)
            menu = t.llm_menu()
            tokens, _origin = clients.window()
        except Exception as exc:
            return show(request, draft, "%s: %s" % (type(exc).__name__, str(exc)[:300]))
        drop_job(draft)
        slides = copy.deepcopy(draft.outline.slides)
        deck_title = draft.outline.deck_title
        brief = dataclasses.replace(draft.brief, n_slides=len(slides))
        rows = [{"index": s.index, "layout": s.layout, "purpose": s.purpose, "state": "pending", "problems": [], "warnings": []}
                for s in slides]
        job = Job(id=uuid.uuid4().hex[:6], rows=rows)
        draft.job = job
        threading.Thread(target=run_job, daemon=True, name="deck-" + job.id,
                         args=(job, draft, t, menu, clients.chat, tokens, slides, deck_title, brief)).start()
        return show(request, draft)

    @router.get("/esquema/{draft_id}/progreso", response_class=HTMLResponse)
    def progress(request: Request, draft_id: str):
        draft = get_draft(draft_id)
        if draft is None or draft.job is None:
            return templates.TemplateResponse(request, "_deck_progreso.html",
                                              {"draft": draft_id, "job": None, "polling": False, "error": ""})
        return show(request, draft)

    @router.get("/descargar/{draft_id}")
    def download(draft_id: str):
        draft = get_draft(draft_id)
        job = draft.job if draft else None
        if job is None or job.status != "done" or not job.path or not Path(job.path).exists():
            return HTMLResponse("No hay una presentación lista para este borrador. Vuelve a /esquema.", status_code=404)
        return FileResponse(job.path, media_type=PPTX_MIME, filename=job.filename)

    return router
