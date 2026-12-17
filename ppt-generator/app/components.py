"""Componentes visuales: layouts "virtuales" que se dibujan con formas nativas de python-pptx.

Cada componente aparece en el menu del LLM como un layout mas (con sus huecos y limites), pero en vez de
placeholders se dibuja sobre el layout "Title Only" del template, con los colores y fuentes de su tema.
Todo es editable en PowerPoint (formas, cuadros de texto y graficas nativas, no imagenes).

El LLM no sabe nada de geometria: solo ve los huecos (card_1_title, step_2_text...) y sus limites.
"""
import math
import re
from dataclasses import dataclass

from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Inches, Pt

BASE_LAYOUT = "Title Only"
TITLE_MAX = 47
# zona de contenido en pulgadas (slide de 13.33 x 7.5). configure(context) la ajusta a cada template
DEFAULT_AREA = (0.42, 1.5, 12.5, 6.7)        # x, arriba, ancho, abajo
AREA_X, AREA_W = DEFAULT_AREA[0], DEFAULT_AREA[2]
AREA_TOP, AREA_BOTTOM = DEFAULT_AREA[1], DEFAULT_AREA[3]
HEADING, BODY = "+mj-lt", "+mn-lt"   # fuentes del tema
CENTER, LEFT = PP_ALIGN.CENTER, PP_ALIGN.LEFT
MIDDLE = MSO_ANCHOR.MIDDLE

# roles que NO llevan barra de idea clave, ni se cuentan como "contenido"
NO_TAKEAWAY_ROLES = {"portada", "divisor", "agenda", "cierre", "mensaje"}
TAKEAWAY_MAX = 100
TAKEAWAY_SLOT = {"kind": "text", "required": False, "max_chars": TAKEAWAY_MAX,
                 "hint": "una frase con la conclusion o idea clave de la diapositiva; no repitas el titulo ni las ideas de arriba"}


# ---------------------------------------------------------------- definicion (lo que ve el LLM)

# campos: (nombre, tipo, max_chars, siempre_opcional, pista)
# extra: huecos sueltos que no se repiten (nombre, tipo, max_chars, obligatorio, pista)
SPECS = [
    {"layout": "Cards", "component": "cards", "role": "tarjetas", "prefix": "card", "min": 2, "max": 4,
     "when_to_use": "De 2 a 4 ideas, conceptos o beneficios de igual peso, cada uno con un titulo corto y una explicacion breve. "
                    "Visual y ligero: buena alternativa a una lista de vinetas",
     "fields": [("title", "text", 26, False, None), ("text", "text", 140, False, None)]},
    {"layout": "Steps", "component": "steps", "role": "proceso", "prefix": "step", "min": 3, "max": 5,
     "when_to_use": "Un proceso, flujo o secuencia de 3 a 5 pasos o etapas que van en orden, cada uno con un titulo corto y una explicacion breve",
     "fields": [("title", "text", 24, False, None), ("text", "text", 95, False, None)]},
    {"layout": "Big Numbers", "component": "stats", "role": "metricas", "prefix": "stat", "min": 2, "max": 4,
     "when_to_use": "De 2 a 4 cifras clave que impactan, cada una con su etiqueta. Usalo SOLO si los pasajes traen cifras reales; "
                    "nunca inventes cifras",
     "fields": [("value", "number", 9, False, "la cifra con su unidad, tal como aparece en los pasajes, por ejemplo 45% o 3.2x"),
                ("label", "text", 34, False, "que mide la cifra"),
                ("text", "text", 85, True, "contexto breve de la cifra")]},
    {"layout": "Timeline", "component": "timeline", "role": "linea_tiempo", "prefix": "event", "min": 3, "max": 5,
     "when_to_use": "Una linea de tiempo o evolucion historica de 3 a 5 hitos en orden cronologico (fechas, versiones, fases), "
                    "cada uno con su fecha o etiqueta, titulo y una explicacion breve",
     "fields": [("label", "text", 14, True, "la fecha, version o fase del hito, por ejemplo 2017 o Fase 1"),
                ("title", "text", 24, False, None), ("text", "text", 90, False, None)]},
    {"layout": "Compare", "component": "compare", "role": "comparacion", "prefix": "row", "min": 3, "max": 5,
     "when_to_use": "Comparar dos cosas (A contra B) criterio por criterio: de 3 a 5 filas, cada una con el criterio y lo que "
                    "aplica a cada lado. Ideal para ventajas y desventajas, antes y despues, opcion A y opcion B",
     "extra": [("left_title", "text", 22, True, "nombre del lado izquierdo"), ("right_title", "text", 22, True, "nombre del lado derecho")],
     "fields": [("label", "text", 22, False, "el criterio que se compara"),
                ("left", "text", 62, False, None), ("right", "text", 62, False, None)]},
    {"layout": "Hub", "component": "hub", "role": "mapa", "prefix": "node", "min": 3, "max": 6,
     "when_to_use": "Un concepto central con 3 a 6 elementos, partes o componentes que giran a su alrededor (mapa de concepto). "
                    "Ideal para componentes de un sistema, tipos o variantes de algo",
     "extra": [("center", "text", 26, True, "el concepto central, en pocas palabras")],
     "fields": [("title", "text", 22, False, None), ("text", "text", 70, False, None)]},
    {"layout": "Layers", "component": "layers", "role": "capas", "prefix": "layer", "min": 3, "max": 5,
     "when_to_use": "Capas o niveles apilados de arriba hacia abajo (arquitectura por capas, jerarquia, niveles de madurez), "
                    "de 3 a 5, cada una con su nombre y una descripcion breve",
     "fields": [("title", "text", 26, False, None), ("text", "text", 85, False, None)]},
    {"layout": "Chart", "component": "chart", "role": "grafica", "prefix": "bar", "min": 3, "max": 6,
     "when_to_use": "Comparar cantidades en una grafica de barras, de 3 a 6 valores. Usalo SOLO si los pasajes traen cifras reales "
                    "comparables entre si (misma unidad); nunca inventes cifras",
     "extra": [("unit", "text", 30, False, "que mide la grafica con su unidad, por ejemplo Tokens por segundo")],
     "numeric": ["value"],
     "fields": [("label", "text", 20, False, None),
                ("value", "number", 9, False, "el numero con su unidad tal como aparece en los pasajes, por ejemplo 45% o 1200")]},
]


def configure(context: dict) -> None:
    """Ajusta la zona de contenido a la del template (context["components"]["area"]); sin dato, la de HPE."""
    global AREA_X, AREA_W, AREA_TOP, AREA_BOTTOM
    area = ((context or {}).get("components") or {}).get("area") or DEFAULT_AREA
    AREA_X, AREA_TOP, AREA_W, AREA_BOTTOM = (float(v) for v in area)


def base_layout_of(context: dict):
    """Nombre del layout sobre el que se dibujan los componentes; None si el template no puede usarlos."""
    comp = (context or {}).get("components", "missing")
    if comp == "missing":
        return BASE_LAYOUT
    return comp["base_layout"] if comp else None


def menu_entries(base_layout: str = BASE_LAYOUT) -> list:
    """Los componentes como entradas de menu (mismo formato que llm_menu.json, mas "items" y "component")."""
    out = []
    for sp in SPECS:
        slots = {"title": {"kind": "text", "required": True, "max_chars": TITLE_MAX}}
        for name, kind, mc, required, hint in sp.get("extra", []):
            slots[name] = {"kind": kind, "required": required, "max_chars": mc}
            if hint:
                slots[name]["hint"] = hint
        for i in range(1, sp["max"] + 1):
            for name, kind, mc, always_opt, hint in sp["fields"]:
                d = {"kind": kind, "required": i <= sp["min"] and not always_opt, "max_chars": mc}
                if hint:
                    d["hint"] = hint
                slots["%s_%d_%s" % (sp["prefix"], i, name)] = d
        items = {"min": sp["min"], "max": sp["max"], "prefix": sp["prefix"], "fields": [f[0] for f in sp["fields"]]}
        if sp.get("numeric"):
            items["numeric"] = sp["numeric"]
        out.append({"layout": sp["layout"], "role": sp["role"], "when_to_use": sp["when_to_use"],
                    "component": sp["component"], "base_layout": base_layout, "items": items, "slots": slots})
    return out


def with_takeaway(menu: list) -> list:
    """Agrega el hueco opcional "takeaway" (idea clave al pie) a los layouts de contenido."""
    for m in menu:
        has_picture = any(d["kind"] == "picture" for d in m["slots"].values())
        if m["role"] not in NO_TAKEAWAY_ROLES and not has_picture and "takeaway" not in m["slots"]:
            m["slots"] = {**m["slots"], "takeaway": dict(TAKEAWAY_SLOT)}
    return menu


def is_item_slot(m: dict, name: str) -> bool:
    it = m.get("items")
    return bool(it) and re.match(r"%s_\d+_" % re.escape(it["prefix"]), name) is not None


def parse_number(text: str):
    """Numero que hay en un texto como "45%", "3.2x", "1,200" o "$2.5M"; None si no hay ninguno."""
    m = re.search(r"\d[\d.,]*", str(text))
    if not m:
        return None
    s = m.group(0).rstrip(".,")
    if "," in s and "." in s:
        s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+", s) else s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _has(v) -> bool:
    return bool(v.strip()) if isinstance(v, str) else bool(v)


def filled_items(content: dict, items: dict) -> list:
    """Numeros de los elementos (1..max) que traen algo."""
    return [i for i in range(1, items["max"] + 1)
            if any(_has(content.get("%s_%d_%s" % (items["prefix"], i, f), "")) for f in items["fields"])]


def collect_items(content: dict, items: dict) -> list:
    """Lista de dicts {campo: valor} de los elementos llenos, en orden."""
    return [{f: content.get("%s_%d_%s" % (items["prefix"], i, f), "") for f in items["fields"]}
            for i in filled_items(content, items)]


# ---------------------------------------------------------------- paleta y primitivas de dibujo

@dataclass
class Palette:
    bg: str
    fg: str
    muted: str
    line: str
    surface: str
    accents: list


def _mix(a: str, b: str, t: float) -> str:
    ca = [int(a[i:i + 2], 16) for i in (0, 2, 4)]
    cb = [int(b[i:i + 2], 16) for i in (0, 2, 4)]
    return "".join("%02X" % round(x + (y - x) * t) for x, y in zip(ca, cb))


def _lum(h: str) -> float:
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return 0.299 * r + 0.587 * g + 0.114 * b


def palette(context: dict) -> Palette:
    """Paleta a partir del tema del template. Supone un template oscuro (fondo dk1, texto claro)."""
    pre = (context.get("theme") or {}).get("palette")
    if pre:
        return Palette(bg=pre["bg"], fg=pre["fg"], muted=pre["muted"], line=pre["line"],
                       surface=_mix(pre["bg"], pre["fg"], 0.07), accents=list(pre["accents"]))
    c = (context.get("theme") or {}).get("colors", {})

    def pick(key, default):
        v = str(c.get(key, ""))
        return v.upper() if len(v) == 6 and all(ch in "0123456789abcdefABCDEF" for ch in v) else default

    bg, fg = pick("dk1", "292D3A"), "FFFFFF"
    accents = [pick(k, d) for k, d in (("accent1", "00E0AF"), ("accent2", "9B84FC"), ("accent3", "65AEF9"), ("accent4", "62E5F6"))]
    return Palette(bg=bg, fg=fg, muted=pick("dk2", "B1B9BE"), line=pick("lt2", "535C66"),
                   surface=_mix(bg, fg, 0.07), accents=accents)


def _contrast(a: str, b: str) -> float:
    def lin(c):
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    lums = []
    for h in (a, b):
        r, g, bl = (lin(int(h[i:i + 2], 16) / 255) for i in (0, 2, 4))
        lums.append(0.2126 * r + 0.7152 * g + 0.0722 * bl)
    hi, lo = max(lums), min(lums)
    return (hi + 0.05) / (lo + 0.05)


def _on(fill: str, pal: Palette) -> str:
    """Color de texto legible sobre un relleno: el del fondo o el del texto del template, el que mas contraste tenga."""
    return max((pal.fg, pal.bg), key=lambda c: _contrast(fill, c))


def _plain(sh):
    """Quita la referencia de estilo del tema (sombras, bordes y degradados por defecto): la forma se ve igual en cualquier visor."""
    st = sh._element.find(qn("p:style"))
    if st is not None:
        sh._element.remove(st)


def _rgb(h: str) -> RGBColor:
    return RGBColor.from_string(h)


def _rect(slide, x, y, w, h, fill: str, shape=MSO_SHAPE.RECTANGLE):
    sh = slide.shapes.add_shape(shape, Inches(x), Inches(y), Inches(w), Inches(h))
    sh.fill.solid()
    sh.fill.fore_color.rgb = _rgb(fill)
    sh.line.fill.background()
    sh.shadow.inherit = False
    _plain(sh)
    return sh


def _ring(slide, x, y, d, color: str, width_pt: float = 2.0):
    """Circulo solo con borde."""
    sh = slide.shapes.add_shape(MSO_SHAPE.OVAL, Inches(x), Inches(y), Inches(d), Inches(d))
    sh.fill.background()
    sh.line.color.rgb = _rgb(color)
    sh.line.width = Pt(width_pt)
    sh.shadow.inherit = False
    _plain(sh)
    return sh


def _line(slide, x1, y1, x2, y2, color: str, width_pt: float = 1.5):
    from pptx.enum.shapes import MSO_CONNECTOR
    c = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Inches(x1), Inches(y1), Inches(x2), Inches(y2))
    c.line.color.rgb = _rgb(color)
    c.line.width = Pt(width_pt)
    _plain(c)
    return c


def _text(slide, x, y, w, h, text, size, color, font=BODY, align=LEFT, anchor=MSO_ANCHOR.TOP):
    tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
    tf = tb.text_frame
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    tf.vertical_anchor = anchor
    p = tf.paragraphs[0]
    p.alignment = align
    r = p.add_run()
    r.text = text
    r.font.size = Pt(size)
    r.font.name = font
    r.font.color.rgb = _rgb(color)
    return tb


def _lines(text: str, width_in: float, size_pt: float, char_w: float = 0.58) -> int:
    """Lineas que ocupa un texto: simula el corte por palabras (que desperdicia espacio al final de cada linea)."""
    cpl = max(1, int(width_in * 72 / (size_pt * char_w)))
    lines, cur = 1, 0
    for word in text.split():
        n = len(word)
        if cur == 0:
            cur = n
        elif cur + 1 + n <= cpl:
            cur += 1 + n
        else:
            lines, cur = lines + 1, n
        while cur > cpl:                 # palabra mas larga que una linea completa
            lines, cur = lines + 1, cur - cpl
    return lines


def _height(text: str, width_in: float, size_pt: float, spacing: float = 1.25) -> float:
    return _lines(text, width_in, size_pt) * size_pt * spacing / 72


def _center_offset(block_h: float, cap: float = 0.7) -> float:
    """Cuanto bajar el bloque para centrarlo en la zona de contenido (sin pasarse de `cap`)."""
    return max(0.0, min(cap, (AREA_BOTTOM - AREA_TOP - block_h) / 2))


# ---------------------------------------------------------------- renderers (regresan el borde inferior usado, en pulgadas)

def render_cards(slide, items: list, pal: Palette, content: dict) -> float:
    n = len(items)
    gap, pad = 0.3, 0.3
    w = (AREA_W - gap * (n - 1)) / n
    ts, bs = {2: 30, 3: 26, 4: 22}[n], {2: 20, 3: 18, 4: 16}[n]
    inner = w - 2 * pad
    layout = [(_height(it["title"], inner, ts, 1.2), _height(it["text"], inner, bs, 1.3)) for it in items]
    card_h = max(0.45 + th + 0.2 + bh + 0.4 for th, bh in layout)
    card_h = min(max(card_h, 3.4), AREA_BOTTOM - AREA_TOP)
    top = AREA_TOP + 0.15 + _center_offset(card_h + 0.15, 0.3)
    for k, (it, (th, bh)) in enumerate(zip(items, layout)):
        x = AREA_X + k * (w + gap)
        _rect(slide, x, top, w, card_h, pal.surface)
        _rect(slide, x, top, w, 0.06, pal.accents[0])
        _text(slide, x + pad, top + 0.35, inner, 0.3, "%02d" % (k + 1), 14, pal.accents[0], HEADING)
        _text(slide, x + pad, top + 0.8, inner, th + 0.05, it["title"], ts, pal.fg, HEADING)
        _text(slide, x + pad, top + 0.8 + th + 0.2, inner, bh + 0.05, it["text"], bs, pal.muted)
    return top + card_h


def render_steps(slide, items: list, pal: Palette, content: dict) -> float:
    n = len(items)
    colw = AREA_W / n
    d = 0.8
    ts, bs = {3: 26, 4: 23, 5: 20}[n], {3: 19, 4: 18, 5: 16}[n]
    inner = colw - 0.4
    hs = [(_height(it["title"], inner, ts, 1.2), _height(it["text"], inner, bs, 1.3)) for it in items]
    th_max, bh_max = max(th for th, _ in hs), max(bh for _, bh in hs)
    block = d + 0.35 + th_max + 0.2 + bh_max
    top = AREA_TOP + 0.2 + _center_offset(block + 0.2, 0.5)
    cy = top + d / 2
    _rect(slide, AREA_X + colw / 2, cy - 0.015, AREA_W - colw, 0.03, pal.line)
    for k, (it, (th, bh)) in enumerate(zip(items, hs)):
        x = AREA_X + k * colw
        _rect(slide, x + colw / 2 - d / 2, top, d, d, pal.accents[0], MSO_SHAPE.OVAL)
        _text(slide, x + colw / 2 - d / 2, top, d, d, str(k + 1), 26, _on(pal.accents[0], pal), HEADING, CENTER, MIDDLE)
        ty = top + d + 0.35
        _text(slide, x + 0.2, ty, inner, th + 0.05, it["title"], ts, pal.fg, HEADING, CENTER)
        _text(slide, x + 0.2, ty + th_max + 0.2, inner, bh + 0.05, it["text"], bs, pal.muted, BODY, CENTER)
    return top + block


def render_stats(slide, items: list, pal: Palette, content: dict) -> float:
    n = len(items)
    gap, pad = 0.3, 0.35
    w = (AREA_W - gap * (n - 1)) / n
    inner = w - pad - 0.3
    vmax, ls, bs = {2: 88, 3: 72, 4: 58}[n], {2: 26, 3: 22, 4: 20}[n], {2: 18, 3: 17, 4: 15}[n]
    sizes = [max(26, min(vmax, int(inner * 72 / (max(1, len(it["value"])) * 0.62)))) for it in items]
    rows = []
    for it, vs in zip(items, sizes):
        lh = _height(it["label"], inner, ls, 1.2)
        bh = _height(it["text"], inner, bs, 1.3) if it["text"].strip() else 0
        rows.append((vs * 1.15 / 72, lh, bh))
    card_h = max(0.45 + vh + 0.15 + lh + (0.15 + bh if bh else 0) + 0.45 for vh, lh, bh in rows)
    card_h = min(max(card_h, 3.4), AREA_BOTTOM - AREA_TOP)
    top = AREA_TOP + 0.15 + _center_offset(card_h + 0.15, 0.3)
    for k, (it, vs, (vh, lh, bh)) in enumerate(zip(items, sizes, rows)):
        x = AREA_X + k * (w + gap)
        _rect(slide, x, top, w, card_h, pal.surface)
        _rect(slide, x, top, 0.07, card_h, pal.accents[0])
        tx = x + pad
        _text(slide, tx, top + 0.45, inner, vh, it["value"], vs, pal.accents[0], HEADING)
        _text(slide, tx, top + 0.45 + vh + 0.15, inner, lh + 0.05, it["label"], ls, pal.fg, HEADING)
        if bh:
            _text(slide, tx, top + 0.45 + vh + 0.15 + lh + 0.15, inner, bh + 0.05, it["text"], bs, pal.muted)
    return top + card_h


def render_timeline(slide, items: list, pal: Palette, content: dict) -> float:
    n = len(items)
    colw = AREA_W / n
    midy = AREA_TOP + 0.2 + (AREA_BOTTOM - AREA_TOP - 0.2) / 2
    bw = min(3.7, colw * 1.9)
    ls, ts, bs = 14, {3: 22, 4: 20, 5: 18}[n], {3: 16, 4: 15, 5: 14}[n]
    _rect(slide, AREA_X, midy - 0.02, AREA_W, 0.04, pal.line)
    bottom = midy + 0.3
    for k, it in enumerate(items):
        cx = AREA_X + colw * (k + 0.5)
        x = min(max(cx - bw / 2, AREA_X), AREA_X + AREA_W - bw)
        has_label = bool(it["label"].strip())
        lh = _height(it["label"], bw, ls, 1.2) if has_label else 0
        th, bh = _height(it["title"], bw, ts, 1.2), _height(it["text"], bw, bs, 1.3)
        total = (lh + 0.08 if has_label else 0) + th + 0.1 + bh
        above = k % 2 == 0
        y = midy - 0.6 - total if above else midy + 0.6
        if above:
            _rect(slide, cx - 0.01, y + total + 0.08, 0.02, midy - 0.2 - (y + total + 0.08), pal.line)
        else:
            _rect(slide, cx - 0.01, midy + 0.2, 0.02, y - 0.08 - (midy + 0.2), pal.line)
            bottom = max(bottom, y + total)
        _rect(slide, cx - 0.18, midy - 0.18, 0.36, 0.36, pal.accents[0], MSO_SHAPE.DIAMOND)
        if has_label:
            _text(slide, x, y, bw, lh, it["label"], ls, pal.accents[0], HEADING, CENTER)
            y += lh + 0.08
        _text(slide, x, y, bw, th + 0.05, it["title"], ts, pal.fg, HEADING, CENTER)
        _text(slide, x, y + th + 0.1, bw, bh + 0.05, it["text"], bs, pal.muted, BODY, CENTER)
    return bottom


def render_compare(slide, items: list, pal: Palette, content: dict) -> float:
    n = len(items)
    lab_w, gap = 2.5, 0.15
    col_w = (AREA_W - lab_w - 2 * gap) / 2
    x_l = AREA_X + lab_w + gap
    x_r = x_l + col_w + gap
    hs, hdr_h = 22, 0.7
    for ts in range(17, 11, -1):         # baja la letra hasta que todas las filas quepan en la zona de contenido
        heights = [max(_height(it["left"], col_w - 0.4, ts, 1.3), _height(it["right"], col_w - 0.4, ts, 1.3),
                       _height(it["label"], lab_w - 0.3, min(16, ts), 1.2)) + (0.45 if ts > 14 else 0.3) for it in items]
        total = hdr_h + 0.12 + sum(heights) + 0.08 * (n - 1)
        if total <= AREA_BOTTOM - AREA_TOP - 0.1:
            break
    top = AREA_TOP + 0.15 + _center_offset(total, 0.3)
    for x, key, col in ((x_l, "left_title", pal.accents[0]), (x_r, "right_title", pal.accents[2])):
        _rect(slide, x, top, col_w, hdr_h, col)
        _text(slide, x + 0.2, top, col_w - 0.4, hdr_h, content.get(key, ""), hs, _on(col, pal), HEADING, CENTER, MIDDLE)
    y = top + hdr_h + 0.12
    for k, (it, h) in enumerate(zip(items, heights)):
        _rect(slide, AREA_X, y, AREA_W, h, pal.surface if k % 2 == 0 else _mix(pal.surface, pal.bg, 0.5))
        _rect(slide, AREA_X, y, 0.06, h, pal.accents[0])
        _text(slide, AREA_X + 0.25, y, lab_w - 0.3, h, it["label"], min(16, ts), pal.muted, HEADING, LEFT, MIDDLE)
        _text(slide, x_l + 0.2, y, col_w - 0.4, h, it["left"], ts, pal.fg, BODY, LEFT, MIDDLE)
        _text(slide, x_r + 0.2, y, col_w - 0.4, h, it["right"], ts, pal.fg, BODY, LEFT, MIDDLE)
        y += h + 0.08
    return y - 0.08


def render_hub(slide, items: list, pal: Palette, content: dict) -> float:
    n = len(items)
    left_n = math.ceil(n / 2)
    sides = [(items[:left_n], True), (items[left_n:], False)]
    cw, ch, ts, bs = 3.9, 1.5, 19, 14
    cx, cy = AREA_X + AREA_W / 2, (AREA_TOP + AREA_BOTTOM) / 2 + 0.05
    span_top, span_bot = AREA_TOP + 0.1, AREA_BOTTOM - 0.1
    placed = []
    for group, is_left in sides:
        m = len(group)
        for j, it in enumerate(group):
            y = (span_top + span_bot) / 2 - ch / 2 if m == 1 else span_top + j * ((span_bot - span_top - ch) / (m - 1))
            x = AREA_X if is_left else AREA_X + AREA_W - cw
            placed.append((it, x, y, is_left))
    for it, x, y, is_left in placed:            # conectores primero, para que queden detras
        _line(slide, cx, cy, x + cw if is_left else x, y + ch / 2, pal.line, 1.5)
    _ring(slide, cx - 1.45, cy - 1.45, 2.9, pal.line, 1.0)
    _rect(slide, cx - 1.2, cy - 1.2, 2.4, 2.4, pal.accents[0], MSO_SHAPE.OVAL)
    center = content.get("center", "")
    size = 24 if len(center) <= 12 else 20 if len(center) <= 20 else 17
    _text(slide, cx - 0.95, cy - 0.95, 1.9, 1.9, center, size, _on(pal.accents[0], pal), HEADING, CENTER, MIDDLE)
    bottom = cy
    for k, (it, x, y, is_left) in enumerate(placed):
        _rect(slide, x, y, cw, ch, pal.surface)
        _rect(slide, x + (cw - 0.06 if is_left else 0), y, 0.06, ch, pal.accents[0])
        _text(slide, x + 0.3, y + 0.18, cw - 0.55, 0.35, it["title"], ts, pal.fg, HEADING)
        th = _height(it["title"], cw - 0.55, ts, 1.2)
        _text(slide, x + 0.3, y + 0.18 + th + 0.08, cw - 0.55, ch - th - 0.4, it["text"], bs, pal.muted)
        bottom = max(bottom, y + ch)
    return bottom


def render_layers(slide, items: list, pal: Palette, content: dict) -> float:
    n = len(items)
    avail, gap = 5.1, 0.1
    h = min(1.1, (avail - gap * (n - 1)) / n)
    ts, bs = (22, 15) if n <= 4 else (20, 14)
    w_top, w_bot = 8.0, AREA_W
    block = n * h + (n - 1) * gap
    top = AREA_TOP + 0.05 + _center_offset(block, 0.3)
    for k, it in enumerate(items):
        w = w_top + (w_bot - w_top) * (k / (n - 1) if n > 1 else 1)
        x = AREA_X + (AREA_W - w) / 2
        y = top + k * (h + gap)
        fill = _mix(pal.accents[0], pal.bg, 0.65 * (k / (n - 1) if n > 1 else 0))
        col = _on(fill, pal)
        _rect(slide, x, y, w, h, fill)
        th = _height(it["title"], w - 0.6, ts, 1.15)
        bh = _height(it["text"], w - 0.6, bs, 1.25)
        off = max(0.05, (h - th - 0.04 - bh) / 2)
        _text(slide, x + 0.3, y + off, w - 0.6, th, it["title"], ts, col, HEADING, CENTER)
        _text(slide, x + 0.3, y + off + th + 0.04, w - 0.6, bh, it["text"], bs, col, BODY, CENTER)
    return top + block


def render_chart(slide, items: list, pal: Palette, content: dict) -> float:
    pairs = [(it["label"], it["value"], parse_number(it["value"])) for it in items]
    pairs = [p for p in pairs if p[2] is not None]
    if not pairs:
        return AREA_TOP
    n = len(pairs)
    unit = str(content.get("unit", "")).strip()
    y0 = AREA_TOP + (0.45 if unit else 0.1)
    if unit:
        _text(slide, AREA_X, AREA_TOP + 0.05, AREA_W, 0.35, unit, 16, pal.muted, BODY)
    cd = CategoryChartData()
    cd.categories = [p[0] for p in pairs]
    cd.add_series(unit or "Valor", [p[2] for p in pairs])
    horizontal = n > 5
    kind = XL_CHART_TYPE.BAR_CLUSTERED if horizontal else XL_CHART_TYPE.COLUMN_CLUSTERED
    h = AREA_BOTTOM - y0 - 0.1
    gf = slide.shapes.add_chart(kind, Inches(AREA_X), Inches(y0), Inches(AREA_W), Inches(h), cd)
    ch = gf.chart
    ch.has_legend = False
    ch.has_title = False
    ch.font.size = Pt(16)
    ch.font.color.rgb = _rgb(pal.fg)
    va, ca = ch.value_axis, ch.category_axis
    va.visible = False
    va.has_major_gridlines = False
    va.minimum_scale = 0
    ca.format.line.color.rgb = _rgb(pal.line)
    ca.tick_labels.font.size = Pt(16)
    ca.tick_labels.font.color.rgb = _rgb(pal.fg)
    if horizontal:
        ca.reverse_order = True
    plot = ch.plots[0]
    plot.gap_width = 70
    plot.vary_by_categories = False
    ser = plot.series[0]
    ser.format.fill.solid()
    ser.format.fill.fore_color.rgb = _rgb(pal.accents[0])
    for i, (_, text, _) in enumerate(pairs):       # etiqueta de cada barra con el texto original (45%, 3.2x...)
        dl = ser.points[i].data_label
        dl.position = XL_LABEL_POSITION.OUTSIDE_END
        tf = dl.text_frame
        tf.text = text
        run = tf.paragraphs[0].runs[0]
        run.font.size = Pt(20)
        run.font.name = HEADING
        run.font.color.rgb = _rgb(pal.fg)
    return AREA_BOTTOM


RENDERERS = {"cards": render_cards, "steps": render_steps, "stats": render_stats, "timeline": render_timeline,
             "compare": render_compare, "hub": render_hub, "layers": render_layers, "chart": render_chart}


def render(slide, entry: dict, content: dict, context: dict) -> float:
    """Dibuja el componente en `slide` (ya creada con el layout base). El titulo lo escribe quien llama.
    Regresa el borde inferior usado, en pulgadas."""
    configure(context)
    items = collect_items(content, entry["items"])
    return RENDERERS[entry["component"]](slide, items, palette(context), content)


def add_takeaway(slide, text: str, context: dict, bottom: float) -> bool:
    """Barra de idea clave debajo del contenido. Solo se dibuja si cabe; regresa si se dibujo."""
    text = str(text).strip()
    if not text:
        return False
    configure(context)
    pal = palette(context)
    size, inner = 18, AREA_W - 0.7
    h = 0.4 + _height(text, inner, size, 1.25)
    y = min(max(bottom + 0.4, AREA_BOTTOM - 2.3), AREA_BOTTOM - 0.7)
    if y + h > AREA_BOTTOM + 0.15 or bottom + 0.3 > y:
        return False
    _rect(slide, AREA_X, y, AREA_W, h, pal.surface)
    _rect(slide, AREA_X, y, 0.07, h, pal.accents[0])
    _text(slide, AREA_X + 0.35, y, inner, h, text, size, pal.fg, HEADING, LEFT, MIDDLE)
    return True
