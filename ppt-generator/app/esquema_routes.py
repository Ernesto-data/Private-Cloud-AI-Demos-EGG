"""Paso 6, pantalla 2: /esquema/<borrador>. Genera el esquema con el LLM y lo deja editar antes del llenado.

El esquema es la parte barata de revisar: una llamada al LLM. Las diapositivas (4c) cuestan una llamada
cada una, asi que aqui es donde conviene corregir el rumbo.

Rutas:
  GET  /esquema/<id>            la pagina (con el esquema si ya existe)
  POST /esquema/<id>/generar    llama al LLM (tarda; la pagina muestra un indicador con segundos)
  POST /esquema/<id>/guardar    toma lo editado, lo valida igual que al LLM y lo guarda
"""
import dataclasses
import re

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from . import outline as O
from . import templates as tpl
from .deck_routes import deck_ctx, drop_job
from .diagnostics import explain_error

ROLE_LABEL = {"portada": "portada", "cierre": "cierre", "divisor": "divisor", "agenda": "agenda",
              "contenido": "lista simple", "comparativo": "con encabezados", "texto": "texto corto",
              "tarjetas": "tarjetas", "proceso": "pasos", "metricas": "cifras", "linea_tiempo": "línea de tiempo",
              "comparacion": "comparación", "mapa": "mapa", "capas": "capas", "grafica": "gráfica",
              "imagen": "con imagen", "mensaje": "mensaje"}
ROW_RE = re.compile(r"diapositivas? (\d+)", re.I)
SOFT_PROBLEMS = ("listas simples",)     # la cuota de listas simples es para el LLM; quien edita decide


def parse_ids(text: str) -> list:
    """'s3, S7 s7' -> ['S3', 'S7']."""
    out = []
    for tok in re.split(r"[\s,;]+", text or ""):
        tok = tok.strip().upper()
        if re.fullmatch(r"S\d+", tok) and tok not in out:
            out.append(tok)
    return out


def need_text(m: dict) -> str:
    """Lo que pide un layout en key_points, en una frase corta."""
    if m is None:
        return ""
    if m.get("items"):
        it = m["items"]
        return "de %d a %d ideas, una por elemento" % (it["min"], it["max"])
    cols = O.columns_of(m)
    if cols:
        return "%d columnas: exactamente %d ideas" % (cols, cols)
    if m["role"] == "agenda":
        item_slots = [d for k, d in m["slots"].items() if k != "title"]
        return "de %d a %d elementos" % (sum(1 for d in item_slots if d.get("required")), len(item_slots))
    return ""


def rows_to_slides(layout, purpose, points, sources, covered) -> list:
    """Arma SlideOutline desde los arreglos paralelos del formulario."""
    cov = {}
    for c in covered:
        a, _, b = str(c).partition(":")
        if a.isdigit() and b.isdigit():
            cov.setdefault(int(a), set()).add(int(b))
    slides = []
    for i in range(len(layout)):
        lines = [ln.strip().lstrip("-*\u2022 ").strip() for ln in (points[i] if i < len(points) else "").splitlines()]
        slides.append(O.SlideOutline(
            index=i + 1, purpose=(purpose[i] if i < len(purpose) else "").strip(), layout=layout[i],
            key_points=[x for x in lines if x], points_covered=sorted(cov.get(i + 1, set())),
            sources=parse_ids(sources[i] if i < len(sources) else "")))
    return slides


def reindex(slides: list) -> list:
    """Despues de quitar una diapositiva: renumera y corre los puntos cubiertos (los puntos no cambian de numero)."""
    for n, s in enumerate(slides, 1):
        s.index = n
    return slides


def check(draft, deck_title: str, slides: list, menu: list):
    """Misma validacion que al LLM, sobre lo que quedo en pantalla. Regresa (problemas, avisos)."""
    layouts = O.usable_layouts(menu, False)
    brief = dataclasses.replace(draft.brief, n_slides=len(slides))
    data = {"deck_title": deck_title, "slides": [
        {"purpose": s.purpose, "layout": s.layout, "key_points": s.key_points,
         "points_covered": s.points_covered, "sources": s.sources} for s in slides]}
    ids = [p.id for p in draft.gathered.passages]
    problems, warnings = O.validate(data, brief, layouts, ids, draft.gathered.mode)
    if not O.MIN_SLIDES <= len(slides) <= O.MAX_SLIDES:
        problems.insert(0, "Deben quedar entre %d y %d diapositivas, hay %d." % (O.MIN_SLIDES, O.MAX_SLIDES, len(slides)))
    soft = [p for p in problems if any(w in p for w in SOFT_PROBLEMS)]
    problems = [p for p in problems if p not in soft]
    return problems, soft + warnings


def make_router(templates, clients, settings, get_draft) -> APIRouter:
    router = APIRouter()

    def editor_ctx(draft, out, note: str = "", clear_deck: bool = False) -> dict:
        t = tpl.get(draft.template_id)
        menu = O.usable_layouts(t.llm_menu(), False)
        by_name = {m["layout"]: m for m in menu}
        by_id = draft.gathered.by_id if draft.gathered else {}
        per_row, general = {}, []
        for p in out.problems:
            m = ROW_RE.search(p)
            if m:
                per_row.setdefault(int(m.group(1)), []).append(p)
            else:
                general.append(p)
        rows = []
        for s in out.slides:
            m = by_name.get(s.layout)
            rows.append({"index": s.index, "layout": s.layout, "purpose": s.purpose, "points": "\n".join(s.key_points),
                         "nrows": min(14, max(2, 1 + sum(max(1, -(-len(k) // 80)) for k in s.key_points))),
                         "covered": set(s.points_covered), "sources": ", ".join(s.sources),
                         "src_help": ["%s: %s | %s" % (i, by_id[i].source, by_id[i].where) for i in s.sources if i in by_id],
                         "need": need_text(m), "problems": per_row.get(s.index, []), "known": m is not None})
        options = [{"name": m["layout"], "label": "%s (%s)" % (m["layout"], ROLE_LABEL.get(m["role"], m["role"])),
                    "when": m["when_to_use"]} for m in menu]
        return {"draft": draft.id, "brief": draft.brief, "out": out, "rows": rows, "options": options, "general": general,
                "puntos": draft.brief.puntos, "has_sources": draft.gathered.mode != "none", "note": note, "clear_deck": clear_deck,
                "usage": [u for u in out.usage if u[2]], "min_slides": O.MIN_SLIDES, "max_slides": O.MAX_SLIDES,
                "total_seconds": sum(u[2] or 0 for u in out.usage)}

    def page_ctx(draft) -> dict:
        t = tpl.get(draft.template_id)
        g = draft.gathered
        return {"draft": draft.id, "brief": draft.brief, "tpl_name": t.name, "presentador": draft.presentador,
                "fecha": draft.fecha, "mode": g.mode if g else "none", "n_passages": len(g.passages) if g else 0,
                "used": g.used_chars if g else 0, "limit": g.limit_chars if g else 0, "missing": settings.missing,
                "min_slides": O.MIN_SLIDES, "max_slides": O.MAX_SLIDES}

    def gone(request):
        return templates.TemplateResponse(request, "esquema.html", {"gone": True})

    def err(request, draft, text, hint=""):
        """Aviso de error. Si ya hay un esquema, se vuelve a pintar debajo para no perderlo."""
        ctx = {"kind": "err", "text": text, "hint": hint}
        if draft is None:
            ctx["text"] = "El borrador ya no está en memoria (se reinició la app o hay más de 8). Vuelve a /crear y dale Preparar."
        elif draft.outline is not None:
            ctx.update(editor_ctx(draft, draft.outline), kind="err", text=text, hint=hint, show="editor")
        else:
            ctx.update(page_ctx(draft), show="generar")
        return templates.TemplateResponse(request, "_esquema_msg.html", ctx)

    @router.get("/esquema/{draft_id}", response_class=HTMLResponse)
    def page(request: Request, draft_id: str):
        draft = get_draft(draft_id)
        if draft is None:
            return gone(request)
        ctx = page_ctx(draft)
        ctx["editor"] = draft.outline is not None
        if ctx["editor"]:
            ctx.update(editor_ctx(draft, draft.outline))
        ctx.update(deck_ctx(draft), has_job=draft.job is not None)
        return templates.TemplateResponse(request, "esquema.html", ctx)

    # "def": la llamada al LLM bloquea y FastAPI la manda a un hilo.
    @router.post("/esquema/{draft_id}/generar", response_class=HTMLResponse)
    def generate(request: Request, draft_id: str, n_slides: int = Form(0)):
        draft = get_draft(draft_id)
        if draft is None:
            return err(request, None, "")

        def msg(text, hint=""):
            return err(request, draft, text, hint)

        if clients is None:
            return msg("Faltan variables de entorno: " + ", ".join(settings.missing))
        if n_slides and n_slides != draft.brief.n_slides:
            draft.brief = dataclasses.replace(draft.brief, n_slides=n_slides)
        bad = draft.brief.problems()
        if bad:
            return msg(" ".join(bad))
        try:
            menu = tpl.get(draft.template_id).llm_menu()
            tokens, _origin = clients.window()
            out = O.generate(draft.brief, draft.gathered, clients.chat, menu, has_images=False, window_tokens=tokens)
        except (O.OutlineError, ValueError, tpl.TemplateError) as exc:
            return msg(str(exc), explain_error(exc))
        except Exception as exc:
            return msg("%s: %s" % (type(exc).__name__, str(exc)[:400]), explain_error(exc))
        draft.outline = out
        drop_job(draft)         # el contenido anterior era de otro esquema
        return templates.TemplateResponse(request, "_esquema_editor.html", editor_ctx(draft, out, clear_deck=True))

    @router.post("/esquema/{draft_id}/guardar", response_class=HTMLResponse)
    def save(request: Request, draft_id: str, deck_title: str = Form(""), delete: str = Form(""),
             layout: list[str] = Form([]), purpose: list[str] = Form([]), points: list[str] = Form([]),
             sources: list[str] = Form([]), covered: list[str] = Form([])):
        draft = get_draft(draft_id)
        if draft is None or draft.outline is None:
            return err(request, draft, "Primero genera el esquema.")
        slides = rows_to_slides(layout, purpose, points, sources, covered)
        note = ""
        if delete.isdigit() and 1 <= int(delete) <= len(slides):
            slides.pop(int(delete) - 1)
            note = "Quité la diapositiva %s." % delete
        reindex(slides)
        menu = tpl.get(draft.template_id).llm_menu()
        problems, warnings = check(draft, deck_title.strip(), slides, menu)
        before = draft.outline.to_dict()
        out = dataclasses.replace(draft.outline, deck_title=deck_title.strip(), slides=slides, problems=problems,
                                  warnings=warnings, ok=not problems)
        draft.outline = out
        changed = out.to_dict() != before
        if changed:
            drop_job(draft)
        if O.MIN_SLIDES <= len(slides) <= O.MAX_SLIDES:
            draft.brief = dataclasses.replace(draft.brief, n_slides=len(slides))
        if not note:
            note = "Cambios guardados." if out.ok else "Guardé los cambios, pero hay cosas por corregir."
        return templates.TemplateResponse(request, "_esquema_editor.html", editor_ctx(draft, out, note, clear_deck=changed))

    return router
