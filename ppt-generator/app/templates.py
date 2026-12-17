"""Biblioteca de templates: precargadas (app/data/templates) y subidas por el usuario.

Para una template subida, analyze() hace automaticamente lo que en el paso 1 se curo a mano para HPE:
detecta que layouts sirven (portada, cierre, divisor, agenda, listas, columnas), nombra sus huecos,
calcula cuanto texto cabe y lee los colores del tema. El resultado se guarda junto al .pptx:

    <id>/template.pptx          la template (sin cambios)
    <id>/template_context.json  geometria, huecos y tema (lo usa build.py)
    <id>/llm_menu.json          lo que ve el LLM (sin geometria)

Uso suelto:
    python -m app.templates list
    python -m app.templates analyze mi_template.pptx [--guardar]
    python -m app.templates remove <id>
"""
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from lxml import etree
from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER as PH
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.util import Emu

from app import components, storage

BUILTIN_DIR = Path(__file__).parent / "data" / "templates"
# Las plantillas que sube la persona viven en DATA_DIR/templates (o en USER_TEMPLATES_DIR). Ver storage.py
USER_DIR = storage.TEMPLATES_DIR
DEFAULT_ID = "hpe-dark-standard-r8"
PPTX, CONTEXT, MENU = "template.pptx", "template_context.json", "llm_menu.json"
MAX_UPLOAD_MB = 40

NS = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main",
      "p": "http://schemas.openxmlformats.org/presentationml/2006/main"}
TEMPLATE_CT = "application/vnd.openxmlformats-officedocument.presentationml.template.main+xml"
PRESENTATION_CT = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
SKIP_TYPES = {PH.FOOTER, PH.SLIDE_NUMBER, PH.DATE}
TITLES = {PH.TITLE, PH.CENTER_TITLE}
BODIES = {PH.BODY, PH.OBJECT}
SIZE_W, SIZE_H, SIZE_TOL = 13.33, 7.5, 0.06


class TemplateError(Exception):
    """Error que se le puede mostrar tal cual al usuario."""


@dataclass
class Template:
    id: str
    name: str
    dir: Path
    builtin: bool
    context: dict

    @property
    def pptx_path(self) -> Path:
        return self.dir / PPTX

    @property
    def base_layout(self):
        return components.base_layout_of(self.context)

    @property
    def warnings(self) -> list:
        return (self.context.get("analysis") or {}).get("warnings", [])

    def llm_menu(self, with_components: bool = True) -> list:
        """Menu que ve el LLM: layouts de la template mas los componentes visuales (si la template los soporta)."""
        from app import outline
        base = self.base_layout
        return outline.load_menu(self.dir / MENU, with_components=bool(with_components and base),
                                 base_layout=base or components.BASE_LAYOUT)

    def palette_view(self) -> dict:
        """Fondo, acentos y si es oscura. Sirve tambien para la de HPE, cuyo contexto curado no trae paleta calculada."""
        pal = components.palette(self.context)
        return {"bg": pal.bg, "accents": list(pal.accents), "dark": luminance(pal.bg) < 0.4}

    def summary(self) -> dict:
        pv = self.palette_view()
        return {"id": self.id, "name": self.name, "builtin": self.builtin,
                "layouts": len(self.context.get("layouts", [])), "dark": pv["dark"],
                "colors": [pv["bg"]] + pv["accents"][:3], "warnings": self.warnings}


# ---------------------------------------------------------------- color

def _rgb(h: str) -> tuple:
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))


def luminance(h: str) -> float:
    def lin(c):
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(c) for c in _rgb(h))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def mix(a: str, b: str, t: float) -> str:
    return "".join("%02X" % round(int(a[i:i + 2], 16) + (int(b[i:i + 2], 16) - int(a[i:i + 2], 16)) * t) for i in (0, 2, 4))


def _hex(v) -> str:
    v = str(v or "").upper().lstrip("#")
    return v if len(v) == 6 and all(c in "0123456789ABCDEF" for c in v) else ""


def read_theme(prs) -> dict:
    master = prs.slide_master
    root = etree.fromstring(master.part.part_related_by(RT.THEME).blob)
    clr = root.find(".//a:clrScheme", NS)
    colors = {}
    for child in clr:
        node = child[0]
        colors[etree.QName(child).localname] = node.get("val") if node.get("val") and len(node.get("val")) == 6 else node.get("lastClr")

    def font(tag):
        n = root.find(".//a:%s/a:latin" % tag, NS)
        return n.get("typeface") if n is not None else ""
    return {"name": clr.get("name"), "fonts": {"heading": font("majorFont"), "body": font("minorFont")}, "colors": colors}


def _scheme_color(el, colors: dict, cmap: dict) -> str:
    """Color de un nodo (schemeClr o srgbClr) ya resuelto con el mapa de colores del master."""
    if el is None:
        return ""
    if el.tag.endswith("srgbClr"):
        return _hex(el.get("val"))
    if el.tag.endswith("schemeClr"):
        val = el.get("val")
        return _hex(colors.get(cmap.get(val, val)))
    return ""


def master_background(prs, colors: dict) -> str:
    """Color de fondo del master (el de los layouts, salvo que ellos pongan el suyo)."""
    m = prs.slide_master._element
    cm = m.find("p:clrMap", NS)
    cmap = dict(cm.attrib) if cm is not None else {}
    bg = m.find(".//p:bg", NS)
    if bg is not None:
        for node in bg.iter():
            if node.tag.endswith("}srgbClr") or node.tag.endswith("}schemeClr"):
                c = _scheme_color(node, colors, cmap)
                if c:
                    return c
    return _hex(colors.get(cmap.get("bg1", "lt1"))) or "FFFFFF"


def theme_palette(prs, theme: dict) -> dict:
    """Colores que usan los componentes: fondo, texto, apagado, linea y 4 acentos legibles sobre el fondo."""
    c = theme["colors"]
    bg = master_background(prs, c)
    cm = prs.slide_master._element.find("p:clrMap", NS)
    cmap = dict(cm.attrib) if cm is not None else {}
    cands = [_hex(c.get(cmap.get("tx1", "dk1"))), _hex(c.get("lt1")), _hex(c.get("dk1"))]
    cands = [x for x in cands if x]
    fg = max(cands, key=lambda x: contrast(x, bg)) if cands else "000000"
    if contrast(fg, bg) < 4.5:
        fg = max(("FFFFFF", "000000"), key=lambda x: contrast(x, bg))
    muted = _hex(c.get("dk2"))
    if not muted or not 3 <= contrast(muted, bg) <= 8:
        muted = mix(fg, bg, 0.35)
    line = _hex(c.get("lt2"))
    if not line or not 1.5 <= contrast(line, bg) <= 4:
        line = mix(bg, fg, 0.25)
    accents = [x for x in (_hex(c.get("accent%d" % i)) for i in range(1, 7)) if x and contrast(x, bg) >= 2.0]
    while len(accents) < 4:
        accents.append(accents[-1] if accents else fg)
    return {"bg": bg, "fg": fg, "muted": muted, "line": line, "accents": accents[:4], "dark": luminance(bg) < 0.4}


# ---------------------------------------------------------------- analisis de layouts

def _ph_type(ph):
    try:
        return ph.placeholder_format.type
    except Exception:
        return None


def _inches(v) -> float:
    return round(Emu(v or 0).inches, 2)


def _font_pt(ph, master, is_title: bool, default: float):
    el = ph._element
    for xp in ("./p:txBody/a:lstStyle/a:lvl1pPr/a:defRPr/@sz", "./p:txBody/a:p/a:r/a:rPr/@sz"):
        r = el.xpath(xp)
        if r:
            return int(r[0]) / 100
    tag = "titleStyle" if is_title else "bodyStyle"
    r = master._element.xpath("./p:txStyles/p:%s/a:lvl1pPr/a:defRPr/@sz" % tag)
    return int(r[0]) / 100 if r else default


def _capacity(w: float, h: float, pt: float, kind: str):
    """Misma estimacion conservadora del paso 1: caracteres por linea, lineas y maximo total."""
    usable = max(w - 0.2 - (0.3 if kind == "bullets" else 0), 0.5)
    cpl = max(4, int(usable * 72 / (pt * 0.52)))
    lines = max(1, int(h * 72 / (pt * (1.3 if kind == "bullets" else 1.2))))
    return cpl, lines, max(8, int(cpl * lines * 0.85))


def _name_role(name: str):
    n = name.lower()
    if re.search(r"agenda|indice|[\u00ed]ndice|contents|\btoc\b|orden del d", n):
        return "agenda"
    if re.search(r"thank|gracias|closing|cierre|\bend\b|q&a|preguntas|contact", n):
        return "cierre"
    if re.search(r"section|divider|secci|separador|break|chapter|cap[i\u00ed]tulo", n):
        return "divisor"
    if re.search(r"cover|portada|title slide|diapositiva de t|opening", n):
        return "portada"
    if re.search(r"quote|cita\b|statement|mensaje|big idea", n):
        return "mensaje"
    return None


@dataclass
class _Ph:
    ph: object
    type: object
    idx: int
    x: float
    y: float
    w: float
    h: float


def _read_phs(layout) -> list:
    out = []
    for ph in layout.placeholders:
        t = _ph_type(ph)
        if t in SKIP_TYPES:
            continue
        out.append(_Ph(ph, t, ph.placeholder_format.idx, _inches(ph.left), _inches(ph.top), _inches(ph.width), _inches(ph.height)))
    return out


def _slot(p: _Ph, master, kind: str, required: bool, hint: str = None, is_title: bool = False) -> dict:
    default = 32 if is_title else 18
    pt = _font_pt(p.ph, master, is_title, default)
    cpl, lines, max_chars = _capacity(p.w, p.h, pt, kind)
    if kind == "text":
        lines = min(lines, 3)
        max_chars = min(max_chars, 70 if is_title else 120)
    d = {"idx": p.idx, "type": str(p.type).split(".")[-1].split(" ")[0], "kind": kind, "required": required,
         "x": p.x, "y": p.y, "w": p.w, "h": p.h, "placeholder_name": p.ph.name,
         "font_pt": pt, "approx_chars_per_line": cpl, "max_lines": lines, "max_chars": max_chars}
    if hint:
        d["hint"] = hint
    return d


def _columns(bodies: list) -> list:
    """Agrupa los huecos de cuerpo por columna (x parecida). Cada columna: lista de huecos de arriba hacia abajo."""
    cols = []
    for p in sorted(bodies, key=lambda q: (q.x, q.y)):
        for col in cols:
            if abs(col[0].x - p.x) < 0.45:
                col.append(p)
                break
        else:
            cols.append([p])
    for col in cols:
        col.sort(key=lambda q: q.y)
    return sorted(cols, key=lambda col: col[0].x)


def _classify(layout, master) -> tuple:
    """Regresa (entrada de menu | None, motivo si se descarta)."""
    phs = _read_phs(layout)
    titles = [p for p in phs if p.type in TITLES]
    subs = [p for p in phs if p.type == PH.SUBTITLE]
    bodies = [p for p in phs if p.type in BODIES]
    others = [p for p in phs if p.type not in TITLES | BODIES and p.type != PH.SUBTITLE]
    if others:
        return None, "trae huecos de imagen, tabla, grafica u otro que aun no se llenan"
    if not titles:
        return None, "no tiene hueco de titulo"
    title = titles[0]
    if any(ph.ph._element.xpath(".//a:bodyPr/@vert[. != 'horz']") for ph in phs):
        return None, "tiene texto vertical"
    if title.w < 0.6 * SIZE_W:
        return None, "el titulo va a un lado y no ocupa el ancho de la diapositiva"
    role = _name_role(layout.name)
    texts = subs + bodies                      # huecos de texto que no son titulo

    def entry(role, when, slots):
        return {"role": role, "when_to_use": when, "slots": slots}

    if role == "portada":
        slots = {"title": _slot(title, master, "text", True, is_title=True)}
        if texts:
            slots["subtitle"] = _slot(texts[0], master, "text", True)
        if len(texts) > 1:
            slots["meta"] = _slot(texts[1], master, "text", False, "autor y fecha")
        return entry("portada", "Portada: primera diapositiva, con el titulo de la presentacion", slots), ""
    if role == "cierre":
        slots = {"title": _slot(title, master, "text", True, is_title=True)}
        if texts:
            slots["contact"] = _slot(texts[0], master, "text", False)
        return entry("cierre", "Cierre: ultima diapositiva (gracias, contacto o preguntas)", slots), ""
    if role == "divisor":
        slots = {"title": _slot(title, master, "text", True, is_title=True)}
        if texts:
            slots["subtitle"] = _slot(texts[0], master, "text", False)
        return entry("divisor", "Separador de seccion con titulo grande", slots), ""
    if role == "agenda" and len(texts) >= 3:
        slots = {"title": _slot(title, master, "text", True, is_title=True)}
        for i, p in enumerate(sorted(texts, key=lambda q: (q.y, q.x))[:8], 1):
            slots["item_%d" % i] = _slot(p, master, "text", i <= 3)
        return entry("agenda", "Lista de los temas de la presentacion", slots), ""
    if role == "mensaje":
        return None, "es un layout de cita o mensaje"
    if not texts:
        return None, "solo trae titulo (se usa como base de los componentes)"
    # contenido: un subtitulo ancho arriba (opcional) y columnas de texto, con o sin encabezado
    intro = None
    wide = [p for p in texts if p.w >= 0.6 * SIZE_W and p.h < 1.3]
    if wide and len(texts) >= 2:
        rest = [p for p in texts if p is not wide[0]]
        if wide[0].y < min(p.y for p in rest):
            intro, texts = wide[0], rest
    cols = _columns(texts)
    if len(cols) > 4:
        return None, "tiene mas de 4 columnas"
    heads, content = [], []
    for col in cols:
        if len(col) == 1:
            heads.append(None)
            content.append(col[0])
        elif len(col) == 2 and col[0].h < 1.3 <= col[1].h:
            heads.append(col[0])
            content.append(col[1])
        else:
            return None, "tiene huecos de texto apilados que no se distinguen como encabezado y contenido"
    n = len(cols)
    has_heads = any(heads)
    if has_heads and not all(heads):
        return None, "solo algunas columnas tienen encabezado"
    slots = {"title": _slot(title, master, "text", True, is_title=True)}
    if intro is not None:
        slots["subtitle"] = _slot(intro, master, "text", True, "frase corta que acompana al titulo")
    if n == 1:
        names = ["content"]
    elif n == 2 and not has_heads:
        names = ["left", "right"]
    else:
        names = ["col%d" % (i + 1) for i in range(n)]
    for i, nm in enumerate(names):
        if heads[i]:
            if n == 1 and intro is None:                 # "titulo, subtitulo y contenido": el encabezado es el subtitulo
                slots["subtitle"] = _slot(heads[i], master, "text", True, "frase corta que acompana al titulo")
            else:
                slots["%s_heading" % nm] = _slot(heads[i], master, "text", True)
        c = content[i]
        kind = "bullets" if c.h >= 1.2 else "text"
        slots[("%s_content" % nm) if (has_heads and n > 1) else nm] = _slot(c, master, kind, True)
    if not any(v["kind"] == "bullets" for v in slots.values()):
        return entry("texto", "Titulo con un texto corto o una frase (sin lista de puntos)", slots), ""
    sub = " con subtitulo" if "subtitle" in slots else ""
    if n == 1:
        when = "Titulo%s y lista de puntos. Layout general de texto" % sub
    elif has_heads:
        when = "%d columnas, cada una con encabezado y sus puntos (comparar o agrupar ideas)%s" % (n, sub)
    else:
        when = "%d columnas de puntos lado a lado%s" % (n, sub)
    return entry("comparativo" if (has_heads and n > 1) else "contenido", when, slots), ""


MAX_PER_ROLE = {"portada": 1, "cierre": 1, "divisor": 2, "agenda": 1}


def prune_variants(layouts: list, skipped: list) -> list:
    """Muchas templates traen 4 portadas o 3 variantes de "titulo y contenido" que solo cambian de lugar el titulo.
    Al LLM le sirve un menu corto: aqui se queda una por rol (dos divisores) y una por forma de huecos."""
    keep, seen, count = set(), {}, {}
    for m in sorted(layouts, key=lambda m: ("picture" in m["layout_name"].lower(), m["index"])):
        role = m["role"]
        if role in MAX_PER_ROLE:
            if count.get(role, 0) < MAX_PER_ROLE[role]:
                count[role] = count.get(role, 0) + 1
                keep.add(m["name"])
            else:
                skipped.append({"index": m["index"], "name": m["name"], "reason": "variante extra de %s" % role})
            continue
        sig = (role, tuple(sorted((k, v["kind"]) for k, v in m["slots"].items())))
        if sig in seen:
            skipped.append({"index": m["index"], "name": m["name"], "reason": 'equivale a "%s"' % seen[sig]})
        else:
            seen[sig] = m["name"]
            keep.add(m["name"])
    return [m for m in layouts if m["name"] in keep]


def _component_base(prs) -> tuple:
    """Layout sobre el que se dibujan los componentes: con titulo y lo menos posible de lo demas."""
    best = None
    for layout in prs.slide_layouts:
        phs = _read_phs(layout)
        if not any(p.type in TITLES for p in phs):
            continue
        extra = sum(1 for p in phs if p.type not in TITLES)
        score = (extra, 0 if layout.name.lower().startswith("title only") or "solo t" in layout.name.lower() else 1)
        if best is None or score < best[0]:
            best = (score, layout, [p for p in phs if p.type in TITLES][0])
    return (best[1], best[2]) if best else (None, None)


def analyze(pptx_path, name: str = "", original: str = "") -> tuple:
    """Analiza una template. Regresa (context, llm_menu). Levanta TemplateError con un mensaje claro si no sirve."""
    try:
        prs = Presentation(str(pptx_path))
    except Exception as exc:
        raise TemplateError("No pude abrir el archivo como presentacion de PowerPoint (%s)." % type(exc).__name__)
    w, h = _inches(prs.slide_width), _inches(prs.slide_height)
    if abs(w - SIZE_W) > SIZE_TOL or abs(h - SIZE_H) > SIZE_TOL:
        raise TemplateError("La template mide %.2f x %.2f in. Por ahora solo acepto el formato panoramico 16:9 de %.2f x %.1f in "
                            "(en PowerPoint: Diseno > Tamano de diapositiva > Panoramica)." % (w, h, SIZE_W, SIZE_H))
    master = prs.slide_master
    theme = read_theme(prs)
    theme["palette"] = theme_palette(prs, theme)
    warnings, layouts, skipped, seen = [], [], [], {}
    for i, layout in enumerate(prs.slide_layouts):
        lname = layout.name or "Layout %d" % (i + 1)
        if lname in seen:                                   # nombres repetidos: se distinguen por orden
            seen[lname] += 1
            lname = "%s (%d)" % (lname, seen[lname])
        else:
            seen[lname] = 1
        m, why = _classify(layout, master)
        if m is None:
            skipped.append({"index": i, "name": lname, "reason": why})
            continue
        layouts.append({"index": i, "name": lname, "layout_name": layout.name, **m})
    layouts = prune_variants(layouts, skipped)
    roles = {m["role"] for m in layouts}
    if not any(m["role"] in ("contenido", "comparativo") for m in layouts):
        raise TemplateError("No encontre ningun layout de titulo con texto. La template necesita al menos uno (por ejemplo "
                            "\"Titulo y objetos\").")
    if "portada" not in roles:
        cand = next((m for m in layouts if m["role"] == "divisor"), None) or next((m for m in layouts if m["role"] in ("contenido", "comparativo")), None)
        raise TemplateError('No encontre una portada. Un layout con nombre como "Title Slide" o "Portada" (titulo y subtitulo) '
                            'es obligatorio.%s' % (' El mas parecido es "%s".' % cand["name"] if cand else ""))
    if "cierre" not in roles:                               # sin cierre propio: se reutiliza la portada
        cover = next(m for m in layouts if m["role"] == "portada")
        slots = {"title": dict(cover["slots"]["title"])}
        extra = cover["slots"].get("subtitle")
        if extra:
            slots["contact"] = {**extra, "required": False}
        layouts.append({"index": cover["index"], "name": cover["name"] + " (cierre)", "layout_name": cover["layout_name"],
                        "role": "cierre", "when_to_use": "Cierre: ultima diapositiva (gracias, contacto o preguntas)", "slots": slots})
        warnings.append('La template no trae layout de cierre; se usa la portada ("%s") para la ultima diapositiva.' % cover["name"])
    base, base_title = _component_base(prs)
    comp = None
    if base is not None:
        top = base_title.y + base_title.h + 0.6
        bottom = h - 0.8
        x = max(base_title.x, 0.3)
        width = w - 2 * x
        if bottom - top < 3.8:
            top = max(bottom - 3.8, 1.2)
            warnings.append("El titulo de los layouts ocupa mucho espacio: los componentes visuales quedan apretados.")
        comp = {"base_layout": base.name, "area": [round(x, 2), round(top, 2), round(width, 2), round(bottom, 2)]}
    else:
        warnings.append("La template no trae un layout con titulo para dibujar tarjetas, pasos, graficas, etc.; se usan solo sus layouts.")
    tid = _slug(name or Path(original or str(pptx_path)).stem)
    context = {
        "schema_version": 2, "template_id": tid, "name": name or Path(original or str(pptx_path)).stem,
        "source_file": Path(original or str(pptx_path)).name,
        "source_sha256": hashlib.sha256(Path(pptx_path).read_bytes()).hexdigest(),
        "slide_size_in": {"width": w, "height": h}, "theme": theme, "components": comp,
        "layouts": layouts, "disabled_layouts": skipped,
        "analysis": {"auto": True, "warnings": warnings},
    }
    return context, llm_menu_of(layouts)


def llm_menu_of(layouts: list) -> list:
    """Lo que ve el LLM de cada layout (sin idx ni geometria)."""
    def slot(s):
        d = {"kind": s["kind"], "required": s["required"], "max_chars": s["max_chars"]}
        if s["kind"] == "bullets":
            d["max_lines"] = s["max_lines"]
        if "hint" in s:
            d["hint"] = s["hint"]
        return d
    return [{"layout": m["name"], "role": m["role"], "when_to_use": m["when_to_use"],
             "slots": {k: slot(v) for k, v in m["slots"].items()}} for m in layouts]


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower().encode("ascii", "ignore").decode()).strip("-")
    return s[:40] or "plantilla"


# ---------------------------------------------------------------- biblioteca

def _load_dir(d: Path, builtin: bool):
    ctx_file = d / CONTEXT
    if not (d / PPTX).exists() or not ctx_file.exists():
        return None
    ctx = json.loads(ctx_file.read_text(encoding="utf-8"))
    return Template(id=d.name, name=ctx.get("name") or d.name, dir=d, builtin=builtin, context=ctx)


def list_templates() -> list:
    out = []
    for root, builtin in ((BUILTIN_DIR, True), (USER_DIR, False)):
        if root.exists():
            for d in sorted(root.iterdir()):
                t = _load_dir(d, builtin) if d.is_dir() else None
                if t:
                    out.append(t)
    out.sort(key=lambda t: (not t.builtin, t.name.lower()))
    return out


def get(template_id: str = "") -> Template:
    template_id = template_id or DEFAULT_ID
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", template_id):
        raise TemplateError("Identificador de template invalido.")
    for root, builtin in ((BUILTIN_DIR, True), (USER_DIR, False)):
        t = _load_dir(root / template_id, builtin)
        if t:
            return t
    raise TemplateError('No existe la template "%s".' % template_id)


def _potx_to_pptx(src: Path, dst: Path) -> None:
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                data = data.decode("utf-8").replace(TEMPLATE_CT, PRESENTATION_CT).encode("utf-8")
            zout.writestr(item, data)


def import_file(filename: str, data: bytes, name: str = "") -> Template:
    """Valida, analiza y guarda una template subida. Regresa la Template guardada."""
    ext = Path(filename).suffix.lower()
    if ext not in (".pptx", ".potx"):
        raise TemplateError("La template debe ser un archivo .pptx o .potx (subiste \"%s\")." % (ext or "sin extension"))
    if not data:
        raise TemplateError("El archivo esta vacio.")
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise TemplateError("El archivo pesa mas de %d MB." % MAX_UPLOAD_MB)
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise TemplateError("El archivo no es una presentacion valida de PowerPoint.")
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / ("in" + ext)
        src.write_bytes(data)
        pptx = Path(tmp) / "t.pptx"
        if ext == ".potx":
            _potx_to_pptx(src, pptx)
        else:
            pptx.write_bytes(data)
        label = (name or Path(filename).stem).strip()
        context, menu = analyze(pptx, label, filename)
        digest = hashlib.sha256(data).hexdigest()[:6]
        tid = "%s-%s" % (_slug(label), digest)
        context["template_id"] = tid
        dest = USER_DIR / tid
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(pptx, dest / PPTX)
        (dest / CONTEXT).write_text(json.dumps(context, ensure_ascii=False, indent=2), encoding="utf-8")
        (dest / MENU).write_text(json.dumps(menu, ensure_ascii=False, indent=1), encoding="utf-8")
    return get(tid)


def remove(template_id: str) -> None:
    t = get(template_id)
    if t.builtin:
        raise TemplateError("Las templates precargadas no se pueden borrar.")
    shutil.rmtree(t.dir)


# ---------------------------------------------------------------- CLI

def describe(context: dict, menu: list) -> str:
    pal = context["theme"]["palette"]
    lines = ["Template: %s  (%.2f x %.2f in)" % (context["name"], context["slide_size_in"]["width"], context["slide_size_in"]["height"]),
             "Tema: fondo %s, texto %s, acentos %s (%s)" % (pal["bg"], pal["fg"], " ".join(pal["accents"]), "oscura" if pal["dark"] else "clara"),
             "Componentes visuales: %s" % ("si, sobre \"%s\", zona %s" % (context["components"]["base_layout"], context["components"]["area"])
                                           if context.get("components") else "no"),
             "", "Layouts usables (%d):" % len(menu)]
    for m in menu:
        lines.append("  [%s] %s: %s" % (m["role"], m["layout"], ", ".join("%s(%s)" % (k, v["kind"][:1]) for k, v in m["slots"].items())))
    off = context.get("disabled_layouts", [])
    lines += ["", "Descartados (%d):" % len(off)] + ["  %s: %s" % (d["name"], d["reason"]) for d in off]
    for w in (context.get("analysis") or {}).get("warnings", []):
        lines.append("AVISO: " + w)
    return "\n".join(lines)


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="python -m app.templates", description="Biblioteca de templates.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    a = sub.add_parser("analyze")
    a.add_argument("archivo")
    a.add_argument("--nombre", default="")
    a.add_argument("--guardar", action="store_true", help="la guarda en la biblioteca de usuario")
    r = sub.add_parser("remove")
    r.add_argument("id")
    args = ap.parse_args(argv[1:])
    try:
        if args.cmd == "list":
            for t in list_templates():
                s = t.summary()
                print("%-34s %-28s %2d layouts  %s%s" % (s["id"], s["name"][:28], s["layouts"], "precargada" if s["builtin"] else "subida",
                                                       "  (%d avisos)" % len(s["warnings"]) if s["warnings"] else ""))
        elif args.cmd == "analyze":
            p = Path(args.archivo)
            if args.guardar:
                t = import_file(p.name, p.read_bytes(), args.nombre)
                print(describe(t.context, json.loads((t.dir / MENU).read_text(encoding="utf-8"))))
                print("\nGuardada como:", t.id)
            else:
                data = p.read_bytes()
                with tempfile.TemporaryDirectory() as tmp:
                    f = Path(tmp) / "t.pptx"
                    if p.suffix.lower() == ".potx":
                        _potx_to_pptx(p, f)
                    else:
                        f.write_bytes(data)
                    ctx, menu = analyze(f, args.nombre, p.name)
                print(describe(ctx, menu))
        else:
            remove(args.id)
            print("Borrada.")
    except TemplateError as exc:
        print("ERROR:", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
