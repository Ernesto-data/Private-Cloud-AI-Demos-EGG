"""Paso 6, pantalla 1: /crear. Eliges template, subes archivos y describes la presentacion.

Al darle "Preparar" la app lee los archivos, calcula embeddings y decide cuanto contexto se manda al LLM.
Eso queda guardado en un borrador (en memoria, por sesion, como en /contexto). La pantalla 2 (esquema, en esquema_routes.py)
arranca de ese borrador con get_draft(id).

Rutas:
  GET  /crear                       la pagina
  POST /crear/plantilla             sube y analiza una template nueva
  GET  /crear/plantilla-info        detalle de la template elegida
  POST /crear/plantilla/borrar      borra una template subida
  POST /crear/preparar              lee archivos, arma el contexto y guarda el borrador
"""
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse

from . import deck_routes, esquema_routes, history, history_routes
from . import templates as tpl
from .context_routes import MAX_BYTES, build_index, load_sources
from .diagnostics import explain_error
from .outline import MAX_SLIDES, MIN_SLIDES, Brief
from .passages import gather

MAX_DRAFTS = 8
MAX_FILES = 10
MAX_PUNTOS = 10
IDIOMAS = [("espanol", "Español"), ("ingles", "Inglés")]
DRAFTS: "OrderedDict[str, Draft]" = OrderedDict()


@dataclass
class Draft:
    """Todo lo que la pantalla 1 deja listo para la pantalla 2."""
    id: str
    template_id: str
    brief: Brief
    presentador: str = ""
    fecha: str = ""
    parsed_list: list = field(default_factory=list)
    index: object = None
    gathered: object = None
    outline: object = None          # lo llena la pantalla 2 (esquema)
    job: object = None              # lo llena la pantalla 3 (llenado y PPTX)
    created: float = field(default_factory=time.time)


def get_draft(draft_id: str):
    return DRAFTS.get(draft_id)


def _keep(draft: Draft) -> str:
    DRAFTS[draft.id] = draft
    while len(DRAFTS) > MAX_DRAFTS:
        DRAFTS.popitem(last=False)
    return draft.id


def split_points(text: str) -> list:
    """Un punto por linea; quita viñetas y renglones vacios."""
    out = []
    for line in (text or "").splitlines():
        line = line.strip().lstrip("-*\u2022 ").strip()
        if line:
            out.append(line[:200])
    return out[:MAX_PUNTOS]


def template_view(t: tpl.Template) -> dict:
    """Datos listos para pintar el detalle de una template."""
    ctx = t.context
    pv = t.palette_view()
    roles = {}
    for m in ctx.get("layouts", []):
        roles[m["role"]] = roles.get(m["role"], 0) + 1
    return {"id": t.id, "name": t.name, "builtin": t.builtin, "dark": pv["dark"],
            "colors": [pv["bg"]] + pv["accents"][:4],
            "n_layouts": len(ctx.get("layouts", [])), "n_off": len(ctx.get("disabled_layouts", [])),
            "roles": roles, "components": bool(ctx.get("components", "x")),
            "warnings": t.warnings, "fonts": (ctx.get("theme") or {}).get("fonts", {}),
            "layouts": [m["name"] for m in ctx.get("layouts", [])],
            "size": ctx.get("slide_size_in", {})}


def make_router(templates, clients, settings) -> APIRouter:
    router = APIRouter()

    def picker_ctx(selected: str = "", message: dict = None) -> dict:
        items = tpl.list_templates()
        ids = [t.id for t in items]
        sel = selected if selected in ids else tpl.DEFAULT_ID
        chosen = next(t for t in items if t.id == sel)
        return {"items": [t.summary() for t in items], "selected": sel, "info": template_view(chosen), "message": message or {}}

    @router.get("/crear", response_class=HTMLResponse)
    def page(request: Request, reusar: str = ""):
        rec = history.load(reusar) if reusar else None
        ctx = picker_ctx(rec["template_id"] if rec else "")
        ctx["prefill"] = {}
        if rec:
            ctx["prefill"] = {"tema": rec.get("tema"), "audiencia": rec.get("audiencia"), "idioma": rec.get("idioma"),
                              "n_slides": rec.get("n_slides"), "puntos": "\n".join(rec.get("puntos") or []),
                              "presentador": rec.get("presentador"), "fecha": rec.get("fecha"),
                              "note": "Reusando los datos de \"%s\". Los archivos no se guardan: vuelve a subirlos." % rec.get("deck_title", "")}
        ctx.update(missing=settings.missing, idiomas=IDIOMAS, min_slides=MIN_SLIDES, max_slides=MAX_SLIDES,
                   max_files=MAX_FILES, max_mb=MAX_BYTES // (1024 * 1024), max_puntos=MAX_PUNTOS,
                   upload_mb=tpl.MAX_UPLOAD_MB)
        return templates.TemplateResponse(request, "crear.html", ctx)

    @router.post("/crear/plantilla", response_class=HTMLResponse)
    def upload_template(request: Request, file: UploadFile = File(None), name: str = Form("")):
        message, selected = {}, ""
        if file is None or not file.filename:
            message = {"kind": "err", "text": "Elige un archivo .pptx o .potx."}
        else:
            try:
                t = tpl.import_file(file.filename, file.file.read(tpl.MAX_UPLOAD_MB * 1024 * 1024 + 1), name)
                selected = t.id
                message = {"kind": "ok", "text": 'Template "%s" analizada y guardada.' % t.name}
            except tpl.TemplateError as exc:
                message = {"kind": "err", "text": str(exc)}
            except Exception as exc:       # archivo raro que python-pptx no esperaba
                message = {"kind": "err", "text": "No pude analizar la template (%s: %s)." % (type(exc).__name__, str(exc)[:200])}
        ctx = picker_ctx(selected, message)
        return templates.TemplateResponse(request, "_crear_plantillas.html", ctx)

    @router.get("/crear/plantilla-info", response_class=HTMLResponse)
    def template_info(request: Request, template_id: str = ""):
        return templates.TemplateResponse(request, "_crear_info.html", picker_ctx(template_id))

    @router.post("/crear/plantilla/borrar", response_class=HTMLResponse)
    def delete_template(request: Request, template_id: str = Form("")):
        try:
            tpl.remove(template_id)
            message = {"kind": "ok", "text": "Template borrada."}
        except tpl.TemplateError as exc:
            message = {"kind": "err", "text": str(exc)}
        return templates.TemplateResponse(request, "_crear_plantillas.html", picker_ctx("", message))

    # "def" y no "async def": leer archivos y pedir embeddings bloquea (igual que en /contexto).
    @router.post("/crear/preparar", response_class=HTMLResponse)
    def prepare(request: Request,
                template_id: str = Form(""), tema: str = Form(""), audiencia: str = Form("general"),
                idioma: str = Form("espanol"), n_slides: int = Form(8), puntos: str = Form(""),
                presentador: str = Form(""), fecha: str = Form(""), pasted: str = Form(""),
                files: list[UploadFile] = File(default=[])):
        ctx = {"ok": False, "error": "", "hint": "", "errors": [], "problems": []}

        def done():
            return templates.TemplateResponse(request, "_crear_resultado.html", ctx)

        try:
            t = tpl.get(template_id)
        except tpl.TemplateError as exc:
            ctx["error"] = str(exc)
            return done()
        brief = Brief(tema.strip(), audiencia.strip() or "general", int(n_slides), idioma.strip(), split_points(puntos))
        ctx["problems"] = brief.problems()
        raw = [(f.filename, f.file.read(MAX_BYTES + 1)) for f in files if f.filename]
        if len(raw) > MAX_FILES:
            ctx["problems"].append("Subiste %d archivos y el maximo es %d." % (len(raw), MAX_FILES))
        if ctx["problems"]:
            return done()
        parsed_list, errors = load_sources(raw, pasted)
        ctx["errors"] = errors
        if (raw or pasted.strip()) and not parsed_list:
            ctx["error"] = "Ningun archivo tenia texto que se pueda leer. Revisa los avisos de arriba."
            return done()
        if parsed_list and clients is None:
            ctx["error"] = "Faltan variables de entorno: " + ", ".join(settings.missing)
            return done()
        try:
            t0 = time.perf_counter()
            index, summary = build_index(parsed_list, clients.embed) if parsed_list else (None, [])
            limit = clients.context_chars() if clients else settings.context_chars
            g = gather(parsed_list, index, brief.tema, brief.puntos, limit)
        except Exception as exc:
            ctx["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:400])
            ctx["hint"] = explain_error(exc)
            return done()
        draft = Draft(id=uuid.uuid4().hex[:12], template_id=t.id, brief=brief, presentador=presentador.strip(),
                      fecha=fecha.strip(), parsed_list=parsed_list, index=index, gathered=g)
        # en modo busqueda la pantalla ya explica que el contexto es grande: se omite el aviso repetido de gather
        warns = [w for w in g.warnings if not (g.mode == "search" and w.startswith("El contexto es grande"))]
        ctx.update(ok=True, draft=_keep(draft), warns=warns, tpl=template_view(t), brief=brief, g=g, summary=summary,
                   seconds=time.perf_counter() - t0, presentador=draft.presentador, fecha=draft.fecha,
                   pct=int(100 * g.used_chars / g.limit_chars) if g.limit_chars else 0,
                   scores=sorted(g.scores.items(), key=lambda kv: kv[1]))
        return done()

    router.include_router(esquema_routes.make_router(templates, clients, settings, get_draft))
    router.include_router(deck_routes.make_router(templates, clients, settings, get_draft))
    router.include_router(history_routes.make_router(templates, clients, settings))
    return router
