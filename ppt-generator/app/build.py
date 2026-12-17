"""Paso 5: arma el PPTX con python-pptx a partir del texto ya redactado (paso 4c).

El LLM nunca toca el PPTX: aqui solo se copia texto a los placeholders del layout.
El mapa hueco -> placeholder (idx) sale de template_context.json (paso 1).
"""
import json
import math
import sys
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER
from pptx.oxml.ns import qn
from pptx.util import Pt

from app import components, templates

TEMPLATE_DIR = Path(__file__).parent / "data" / "templates" / "hpe-dark-standard-r8"
TEMPLATE_FILE = "template.pptx"
CONTEXT_FILE = "template_context.json"


class BuildError(Exception):
    pass


@dataclass
class BuildReport:
    path: str = ""
    slides: int = 0
    warnings: list = field(default_factory=list)


# ---------------------------------------------------------------- plantilla

def load_template(template_dir=TEMPLATE_DIR) -> tuple:
    """Regresa (ruta_del_pptx, contexto). El contexto trae, por layout, su indice y el idx de cada hueco."""
    d = Path(template_dir)
    pptx, ctx = d / TEMPLATE_FILE, d / CONTEXT_FILE
    if not pptx.exists() or not ctx.exists():
        raise BuildError("Falta %s o %s en %s" % (TEMPLATE_FILE, CONTEXT_FILE, d))
    return pptx, json.loads(ctx.read_text(encoding="utf-8"))


def new_presentation(pptx_path) -> Presentation:
    """Abre el template y borra las slides de muestra, dejando solo los layouts."""
    prs = Presentation(str(pptx_path))
    ids = prs.slides._sldIdLst
    for sld in list(ids):
        prs.part.drop_rel(sld.rId)       # al guardar, la slide ya no es alcanzable y no se escribe
        ids.remove(sld)
    return prs


def layouts_by_name(context: dict) -> dict:
    """Layouts del template mas los componentes visuales (que se dibujan sobre un layout base)."""
    out = {l["name"]: l for l in context["layouts"]}
    base = components.base_layout_of(context)
    if base:
        out.update({m["layout"]: m for m in components.menu_entries(base)})
    return out


# ---------------------------------------------------------------- armado

def _remove(shape):
    shape._element.getparent().remove(shape._element)


MAX_GROW = 1.5       # las listas pueden crecer hasta 1.5 veces el tamano base del template
FILL_HEIGHT = 0.7    # y usar hasta el 70% del alto del hueco, para que respire
GROW_SINGLE, GROW_MULTI = 28, 22     # tope en pt: una sola columna / varias columnas (sin encabezados)


def grow_cap(entry: dict):
    """Hasta cuantos pt pueden crecer las listas de este layout. None = no crecen (con encabezados el texto
    ya compite con ellos y no debe ser mas grande)."""
    if any(k.endswith("_heading") for k in entry["slots"]):
        return None
    n_lists = sum(1 for d in entry["slots"].values() if d["kind"] == "bullets")
    return GROW_MULTI if n_lists >= 2 else GROW_SINGLE


def list_height(items: list, slot: dict, size: float) -> float:
    """Alto estimado (pulgadas) de una lista a `size` pt dentro de un hueco del template."""
    base, cpl0 = slot.get("font_pt") or size, slot.get("approx_chars_per_line") or 60
    cpl = max(1, cpl0 * base / size)
    lines = sum(max(1, math.ceil(len(t) / cpl)) for t in items)
    return (lines * size * 1.25 + (len(items) - 1) * size * 0.6) / 72


def fit_size(items: list, slot: dict, cap=None):
    """Tamano de letra (pt) mayor al base si el texto ocupa poco; None si se queda en el del template."""
    base, cpl0, h_in = slot.get("font_pt"), slot.get("approx_chars_per_line"), slot.get("h")
    if not (base and cpl0 and h_in and cap):
        return None
    for size in range(min(int(base * MAX_GROW), cap), int(base), -2):
        if list_height(items, slot, size) <= h_in * FILL_HEIGHT:
            return size
    return None


def _write(shape, kind: str, value, slot: dict = None, cap=None) -> float:
    """Escribe el texto en el placeholder. Regresa el borde inferior estimado (pulgadas), 0 si no es una lista."""
    tf = shape.text_frame
    bottom = 0.0
    if kind == "bullets":
        items = value if isinstance(value, list) else [str(value)]
        tf.text = items[0]
        for t in items[1:]:
            tf.add_paragraph().text = t
        size = fit_size(items, slot or {}, cap)
        if size:
            for para in tf.paragraphs:
                for run in para.runs:
                    run.font.size = Pt(size)
        if slot and slot.get("y") is not None:
            bottom = slot["y"] + 1.15 * list_height(items, slot, size or slot.get("font_pt") or 18)
    else:
        tf.text = value if isinstance(value, str) else " ".join(value)
    return bottom


def _add_slide_number(slide):
    """Copia el numero de slide del layout (ya es un campo automatico) a la slide."""
    for ph in slide.slide_layout.placeholders:
        if ph.placeholder_format.type == PP_PLACEHOLDER.SLIDE_NUMBER:
            sp = deepcopy(ph._element)
            cnv = sp.find(qn("p:nvSpPr")).find(qn("p:cNvPr"))
            for ext in cnv.findall(qn("a:extLst")):
                cnv.remove(ext)
            ids = [int(x) for x in slide.shapes._spTree.xpath("//p:cNvPr/@id")]
            cnv.set("id", str(max(ids + [1]) + 1))
            slide.shapes._spTree.append(sp)
            return


def _find_layout(prs, entry: dict):
    if entry.get("component"):
        for l in prs.slide_layouts:
            if l.name == entry["base_layout"]:
                return l
        raise BuildError('El template no tiene el layout base "%s" que usa el componente "%s".' % (entry["base_layout"], entry["layout"]))
    layout = prs.slide_layouts[entry["index"]]
    expected = entry.get("layout_name", entry["name"])      # layout_name: nombre real en el pptx (los repetidos se renombran)
    if layout.name != expected:
        raise BuildError('El layout %d es "%s" y el contexto dice "%s": el template no coincide.'
                         % (entry["index"], layout.name, expected))
    return layout


def add_slide(prs, entry: dict, content: dict, notes: str = "", context: dict = None) -> list:
    """Agrega una slide con el layout `entry` (o componente) y llena sus huecos. Regresa avisos."""
    warnings = []
    slide = prs.slides.add_slide(_find_layout(prs, entry))
    if entry.get("component"):
        title = content.get("title", "")
        if slide.shapes.title is not None and str(title).strip():
            slide.shapes.title.text_frame.text = str(title)
        bottom = components.render(slide, entry, content, context or {})
        components.add_takeaway(slide, content.get("takeaway", ""), context or {}, bottom)
        for ph in list(slide.placeholders):
            if not (ph.has_text_frame and ph.text_frame.text.strip()):
                _remove(ph)
        _add_slide_number(slide)
        if notes:
            slide.notes_slide.notes_text_frame.text = notes
        return warnings
    by_idx = {ph.placeholder_format.idx: ph for ph in slide.placeholders}
    takeaway = str(content.get("takeaway", "") or "")
    bottom = 2.2
    for name, value in content.items():
        if name == "takeaway":
            continue
        slot = entry["slots"].get(name)
        if slot is None:
            warnings.append('El hueco "%s" no existe en "%s"; se ignora.' % (name, entry["name"]))
            continue
        empty = not value if isinstance(value, list) else not str(value).strip()
        ph = by_idx.get(slot["idx"])
        if ph is None:
            if not empty:
                warnings.append('El layout "%s" no trae el placeholder del hueco "%s".' % (entry["name"], name))
            continue
        if not empty:
            bottom = max(bottom, _write(ph, slot["kind"], value, slot, grow_cap(entry)))
    # placeholders que quedaron vacios (opcionales sin dato, huecos sin usar): fuera, para que no salga "Click to add text"
    for ph in list(slide.placeholders):
        if not (ph.has_text_frame and ph.text_frame.text.strip()):
            _remove(ph)
    components.add_takeaway(slide, takeaway, context or {}, bottom)
    _add_slide_number(slide)
    if notes:
        slide.notes_slide.notes_text_frame.text = notes
    return warnings


def source_notes(sources: list, labels: dict) -> str:
    lines = [labels[s] for s in sources if s in labels]
    return ("Fuentes:\n" + "\n".join("- " + x for x in dict.fromkeys(lines))) if lines else ""


def build_deck(template_dir, deck_title: str, filled_slides: list, out_path, labels: dict = None) -> BuildReport:
    """filled_slides: lista de FilledSlide (app.fill). labels: id de pasaje -> "archivo | pagina" (para las notas)."""
    pptx_path, context = load_template(template_dir)
    entries = layouts_by_name(context)
    prs = new_presentation(pptx_path)
    report = BuildReport()
    for s in filled_slides:
        entry = entries.get(s.layout)
        if entry is None:
            report.warnings.append('Diapositiva %d: el layout "%s" no esta en el template.' % (s.index, s.layout))
            continue
        for w in add_slide(prs, entry, s.content, source_notes(s.sources, labels or {}), context):
            report.warnings.append("Diapositiva %d: %s" % (s.index, w))
        report.slides += 1
    prs.core_properties.title = deck_title
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_path))
    report.path = str(out_path)
    return report


# ---------------------------------------------------------------- prueba suelta

def main(argv):
    import argparse

    ap = argparse.ArgumentParser(prog="python -m app.build", description="Pipeline completo (4b, 4c) y arma el PPTX (5).")
    ap.add_argument("archivos", nargs="*", help="archivos o una carpeta (opcional)")
    ap.add_argument("--tema", required=True)
    ap.add_argument("--audiencia", default="general")
    ap.add_argument("--slides", type=int, default=8)
    ap.add_argument("--idioma", default="espanol")
    ap.add_argument("--punto", action="append", default=[])
    ap.add_argument("--retries", type=int, default=2)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--plantilla", default="", help="id de la template (python -m app.templates list); por defecto la de HPE")
    ap.add_argument("--salida", default="/salida/presentacion.pptx", help="ruta del PPTX a generar")
    args = ap.parse_args(argv[1:])
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    from app import outline as O
    from app.config import Settings
    from app.fill import fill_all
    from app.llm import ModelClients
    from app.passages import gather, run
    settings = Settings.from_env()
    if settings.missing:
        print("Faltan variables de entorno: " + ", ".join(settings.missing))
        return 1
    clients = ModelClients(settings)
    tokens, origin = clients.window()
    limit = args.limit or clients.context_chars()
    print("Ventana del LLM: %d tokens (%s) | limite de contexto %d caracteres" % (tokens, origin, limit))
    brief = O.Brief(args.tema, args.audiencia, args.slides, args.idioma, args.punto)
    bad = brief.problems()
    if bad:
        print(" ".join(bad))
        return 1
    try:
        g = run(args.archivos, args.tema, args.punto, limit, clients.embed) if args.archivos else gather([], None, args.tema, args.punto, limit)
        print("Contexto: modo %s, %d pasajes, %d caracteres" % (g.mode, len(g.passages), g.used_chars))
        tpl = templates.get(args.plantilla)
        menu = tpl.llm_menu()
        outline = O.generate(brief, g, clients.chat, menu, has_images=False, max_retries=args.retries, window_tokens=tokens)
    except Exception as exc:
        print("Fallo antes de armar el PPTX:", type(exc).__name__, str(exc)[:300])
        return 2
    print("[4b] Esquema: %d intento(s), %s, %d diapositivas" % (outline.attempts, "OK" if outline.ok else "CON PROBLEMAS", len(outline.slides)))
    for p in outline.problems:
        print("PROBLEMA:", p)
    if not outline.slides:
        return 3
    filled = fill_all(brief, outline, g, clients.chat, menu, max_retries=args.retries, workers=args.workers, window_tokens=tokens)
    print("[4c] Llenado: %s" % ("TODO OK" if filled.ok else "CON PROBLEMAS"))
    for s in filled.slides:
        for p in s.problems:
            print("  PROBLEMA diapositiva %d: %s" % (s.index, p))
        for w in s.warnings:
            print("  AVISO diapositiva %d: %s" % (s.index, w))
    labels = {sid: "%s | %s" % (p.source, p.where) for sid, p in g.by_id.items()}
    try:
        rep = build_deck(tpl.dir, outline.deck_title, filled.slides, args.salida, labels)
    except (BuildError, templates.TemplateError) as exc:
        print("Fallo al armar el PPTX:", exc)
        return 2
    print("\n[5] PPTX: %d diapositivas -> %s" % (rep.slides, rep.path))
    for w in rep.warnings:
        print("AVISO:", w)
    return 0 if (outline.ok and filled.ok) else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv))
