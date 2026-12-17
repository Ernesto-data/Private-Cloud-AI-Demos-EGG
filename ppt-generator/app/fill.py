"""Paso 4c: llena los huecos de cada diapositiva del esquema.

Una llamada al LLM por diapositiva. El esquema JSON de cada llamada sale de los
huecos del layout (llaves = nombres de hueco). Se valida largo y lineas por hueco,
y si algo falla se reintenta solo esa diapositiva con la lista de problemas.

El LLM nunca toca el PPTX: aqui solo se produce texto.
"""
import json
import math
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from app import components
from app.outline import (Brief, KIND_LABEL, _schema_unsupported, columns_of, correction_message,
                         load_menu, parse_json)

MAX_PASSAGE_CHARS = 12000     # tope de contexto por diapositiva (~4000 tokens)
DEFAULT_LINES = 12            # si una lista no trae max_lines
MAX_BULLETS = 6               # una slide se lee de un vistazo: los huecos grandes no son para llenarlos
MAX_BULLET_CHARS = 110        # largo maximo de un elemento de lista
EM_DASH = "\u2014"

SYSTEM = ("Eres un redactor de presentaciones. Escribes el texto final de UNA diapositiva, "
          "con frases cortas y claras. Respondes SOLO con un objeto JSON, sin texto antes ni despues.")


# ---------------------------------------------------------------- datos

@dataclass
class FilledSlide:
    index: int
    layout: str
    purpose: str = ""
    content: dict = field(default_factory=dict)     # hueco -> texto (str) o lista de textos
    sources: list = field(default_factory=list)     # ids de pasajes (vienen del esquema)
    ok: bool = False
    attempts: int = 0
    problems: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    usage: list = field(default_factory=list)       # (tokens_entrada, tokens_salida, segundos) por intento


@dataclass
class Filled:
    slides: list = field(default_factory=list)
    schema_mode: str = "json_schema"

    @property
    def ok(self) -> bool:
        return bool(self.slides) and all(s.ok for s in self.slides)

    def to_dict(self) -> dict:
        return {"slides": [{"index": s.index, "layout": s.layout, "content": s.content, "sources": s.sources,
                            "ok": s.ok, "problems": s.problems, "warnings": s.warnings} for s in self.slides]}


# ---------------------------------------------------------------- huecos y esquema

def fillable_slots(m: dict) -> dict:
    """Huecos que escribe el LLM: todos menos las imagenes (esas las resuelve el paso 5)."""
    return {k: d for k, d in m["slots"].items() if d["kind"] != "picture"}


def chars_per_line(d: dict) -> int:
    return max(1, d["max_chars"] // (d.get("max_lines") or DEFAULT_LINES))


def build_slide_schema(slots: dict) -> dict:
    props = {}
    for name, d in slots.items():
        if d["kind"] == "bullets":
            props[name] = {"type": "array", "items": {"type": "string", "minLength": 1},
                           "minItems": 1 if d["required"] else 0, "maxItems": min(MAX_BULLETS, d.get("max_lines") or DEFAULT_LINES)}
        else:
            props[name] = {"type": "string", "minLength": 1} if d["required"] else {"type": "string"}
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def slide_response_format(schema: dict) -> dict:
    return {"type": "json_schema", "json_schema": {"name": "slide", "strict": True, "schema": schema}}


# ---------------------------------------------------------------- prompt

def describe_slots(slots: dict) -> str:
    lines = []
    for name, d in slots.items():
        need = "obligatorio" if d["required"] else 'opcional (sin dato: %s)' % ("[]" if d["kind"] == "bullets" else '""')
        hint = (" Debe ser: " + d["hint"] + ".") if d.get("hint") else ""
        if d["kind"] == "bullets":
            n = d.get("max_lines") or DEFAULT_LINES
            lines.append("- %s: lista de frases cortas (hasta %d elementos de %d caracteres o menos), %s, maximo %d caracteres en total y %d lineas (unos %d caracteres por linea).%s"
                         % (name, MAX_BULLETS, MAX_BULLET_CHARS, need, d["max_chars"], n, chars_per_line(d), hint))
        else:
            lines.append("- %s: %s, %s, maximo %d caracteres.%s" % (name, KIND_LABEL.get(d["kind"], d["kind"]), need, d["max_chars"], hint))
    return "\n".join(lines)


def pick_passages(source_ids: list, gathered) -> tuple:
    """Pasajes citados por la diapositiva, hasta MAX_PASSAGE_CHARS. Regresa (lista, cuantos se dejaron fuera)."""
    chosen, used, dropped = [], 0, 0
    for sid in source_ids:
        p = gathered.by_id.get(sid)
        if p is None:
            continue
        if chosen and used + len(p.text) > MAX_PASSAGE_CHARS:
            dropped += 1
            continue
        chosen.append(p)
        used += len(p.text)
    return chosen, dropped


def build_slide_messages(brief: Brief, deck_title: str, outline_slides: list, slide, m: dict, passages: list) -> list:
    slots = fillable_slots(m)
    overview = "\n".join(("%s%d. %s: %s" % (">>> ", s.index, s.layout, s.purpose)) if s.index == slide.index else
                         ("%s%d. %s: %s | ideas: %s" % ("    ", s.index, s.layout, s.purpose, "; ".join(s.key_points)))
                         for s in outline_slides)
    ideas = "\n".join("- " + k for k in slide.key_points) or "(ninguna)"
    cols = columns_of(m)
    extra = ""
    it = m.get("items")
    if it:
        extra = ("\n8. Este layout tiene de %d a %d elementos (%s_1, %s_2...). Hay %d ideas: una por elemento, en orden. "
                 "Llena los elementos en orden y deja vacios (cadena vacia) los que no uses; nunca dejes uno vacio entre dos llenos."
                 % (it["min"], it["max"], it["prefix"], it["prefix"], len(slide.key_points)))
    elif cols:
        extra = ("\n8. Este layout tiene %d columnas: las %d ideas van en orden, una por columna, de izquierda a derecha "
                 "(en el orden en que aparecen los huecos). Si la columna tiene encabezado, que sea corto." % (cols, cols))
    if passages:
        ctx_rule = ("Basate solo en los pasajes. No inventes datos, cifras, nombres ni fechas que no esten en ellos.")
        ctx_block = "\n\n".join(p.render() for p in passages)
    else:
        ctx_rule = ("No hay pasajes para esta diapositiva: usa solo el titulo, el esquema y las ideas. "
                    "No inventes datos, cifras, nombres ni fechas.")
        ctx_block = "(sin pasajes)"
    user = f"""Presentacion: {deck_title}
Tema: {brief.tema}
Audiencia: {brief.audiencia}
Idioma de todo el texto: {brief.idioma}

Esquema completo (con las ideas de cada diapositiva, para dar coherencia):
{overview}

Diapositiva a redactar: {slide.index} de {len(outline_slides)}
Layout: {m["layout"]} [{m["role"]}]
Objetivo: {slide.purpose}
Ideas a desarrollar:
{ideas}

Huecos (la llave del JSON es el nombre del hueco):
{describe_slots(slots)}

Reglas:
1. Responde un objeto JSON con exactamente esas llaves.
2. Respeta los maximos. Los huecos son grandes pero no son para llenarlos: una diapositiva debe leerse de un vistazo.
3. Listas: un elemento por idea a desarrollar (puedes sumar uno o dos de apoyo), maximo {MAX_BULLETS} elementos de {MAX_BULLET_CHARS} caracteres o menos. Frases cortas, sin vinetas, sin numeracion y sin punto final.
4. Escribe solo sobre las ideas de ESTA diapositiva. Lo que ya cubren las otras (ver el esquema) no se repite aqui.
5. {ctx_rule}
6. Hueco opcional sin dato: cadena vacia (lista vacia si es lista). Nunca inventes autor, fecha ni contacto.
7. No uses guiones largos (raya). Usa comas o puntos.{extra}

Pasajes:
{ctx_block}

Ahora responde solo con el JSON de la diapositiva."""
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


# ---------------------------------------------------------------- validacion

BULLET_MARK = re.compile(r"^\s*(?:[-*\u2022\u25cf]|\d+[.)])\s+")


def clean_text(v) -> str:
    s = str(v).replace(EM_DASH, ",")
    s = re.sub(r"\s+,", ",", s)
    return " ".join(s.split())


def clean_value(d: dict, v):
    """Normaliza lo que dijo el LLM. Regresa None si el tipo no es el esperado."""
    if d["kind"] == "bullets":
        if not isinstance(v, list):
            return None
        items = [clean_text(BULLET_MARK.sub("", x)) for x in v if isinstance(x, str)]
        return [x for x in items if x]
    if not isinstance(v, str):
        return None
    return clean_text(v)


def est_lines(items: list, cpl: int) -> int:
    return sum(max(1, math.ceil(len(x) / cpl)) for x in items)


def validate_slots(data, slots: dict, items: dict = None) -> tuple:
    """Regresa (problemas, contenido_limpio). `items` es el dict "items" de un componente (elementos repetidos)."""
    if not isinstance(data, dict):
        return ["La respuesta debe ser un objeto JSON con los huecos como llaves."], {}
    problems, content = [], {}
    for name, d in slots.items():
        if name not in data:
            problems.append('Falta el hueco "%s".' % name)
            continue
        v = clean_value(d, data[name])
        if v is None:
            problems.append('El hueco "%s" debe ser %s.' % (name, "una lista de textos" if d["kind"] == "bullets" else "un texto"))
            continue
        content[name] = v
        if not v:
            if d["required"]:
                problems.append('El hueco "%s" es obligatorio y esta vacio.' % name)
            continue
        if d["kind"] == "bullets":
            total = sum(len(x) for x in v)
            n = d.get("max_lines") or DEFAULT_LINES
            lines = est_lines(v, chars_per_line(d))
            if len(v) > MAX_BULLETS:
                problems.append('El hueco "%s" tiene %d elementos y el maximo es %d. Junta ideas parecidas o quita las menos importantes.'
                                % (name, len(v), MAX_BULLETS))
            long_items = [x for x in v if len(x) > MAX_BULLET_CHARS]
            if long_items:
                problems.append('El hueco "%s" tiene %d elemento(s) de mas de %d caracteres (el mas largo tiene %d). Hazlos mas cortos, una sola idea cada uno.'
                                % (name, len(long_items), MAX_BULLET_CHARS, max(len(x) for x in long_items)))
            if total > d["max_chars"]:
                problems.append('El hueco "%s" suma %d caracteres y el maximo es %d. Acorta las frases o quita elementos, sin cortar palabras a la mitad.'
                                % (name, total, d["max_chars"]))
            elif lines > n:
                problems.append('El hueco "%s" ocuparia unas %d lineas y el maximo es %d (caben unos %d caracteres por linea). Acorta las frases.'
                                % (name, lines, n, chars_per_line(d)))
        else:
            if len(v) > d["max_chars"]:
                problems.append('El hueco "%s" tiene %d caracteres y el maximo es %d. Reescribelo mas corto, sin cortar palabras a la mitad.'
                                % (name, len(v), d["max_chars"]))
            if d["kind"] == "number" and not re.search(r"\d", v):
                problems.append('El hueco "%s" debe ser una cifra con su unidad (por ejemplo 45%%), tiene "%s".' % (name, v))
    if items:
        for f in items.get("numeric", []):          # p. ej. los valores de una grafica deben empezar con un numero
            for i in components.filled_items(content, items):
                v = content.get("%s_%d_%s" % (items["prefix"], i, f), "")
                if isinstance(v, str) and v and components.parse_number(v) is None:
                    problems.append('El hueco "%s_%d_%s" debe contener un numero (por ejemplo 45%% o 1200), tiene "%s".'
                                    % (items["prefix"], i, f, v))
        got = components.filled_items(content, items)
        if len(got) < items["min"]:
            problems.append("Este layout necesita al menos %d elementos llenos y tiene %d." % (items["min"], len(got)))
        elif got != list(range(1, len(got) + 1)):
            problems.append("Llena los elementos en orden (1, 2, 3...), sin dejar un elemento vacio entre otros llenos.")
    return problems, content


FIGURE = re.compile(r"\d[\d.,]*\d|\d")


def figures(text: str) -> set:
    """Cifras de 2 o mas digitos, sin separadores (3.2 y 3,2 cuentan igual). Las de 1 digito se ignoran."""
    out = set()
    for m in FIGURE.finditer(text):
        digits = re.sub(r"[.,]", "", m.group(0))
        if len(digits) >= 2:
            out.add(digits)
    return out


def figure_warnings(content: dict, support_text: str) -> list:
    flat = " ".join(" ".join(v) if isinstance(v, list) else v for v in content.values())
    missing = sorted(figures(flat) - figures(support_text))
    return ['La cifra "%s" no aparece en los pasajes de esta diapositiva ni en tu brief. Revisala.' % x for x in missing]


TERM = re.compile(r"[A-Za-z][A-Za-z0-9]*")


def technical_terms(text: str) -> set:
    """Siglas y nombres tecnicos (BERT, RoBERTa, GPT, T5, MoE): con 2 o mas mayusculas, o mayuscula y digito."""
    out = set()
    for w in TERM.findall(text):
        upper = sum(1 for ch in w if ch.isupper())
        if len(w) >= 2 and (upper >= 2 or (upper >= 1 and any(ch.isdigit() for ch in w))):
            out.add(w.lower())
    return out


def term_warnings(content: dict, support_text: str) -> list:
    flat = " ".join(" ".join(v) if isinstance(v, list) else v for v in content.values())
    have = {w.lower() for w in TERM.findall(support_text)}
    missing = sorted(t for t in technical_terms(flat) if t not in have)
    shown = {w.lower(): w for w in TERM.findall(flat)}
    return ['El termino "%s" no aparece en los pasajes de esta diapositiva. Revisalo.' % shown.get(t, t) for t in missing]


# ---------------------------------------------------------------- orquestacion

def _call(chat, messages, max_tokens, schema, state):
    """Llama al LLM con esquema estricto; si el servidor no lo acepta, cae a JSON libre (para todas las slides)."""
    for _ in range(2):
        rf = slide_response_format(schema) if state["mode"] == "json_schema" else {"type": "json_object"}
        try:
            return chat(messages, max_tokens=max_tokens, response_format=rf)
        except Exception as exc:
            if state["mode"] == "json_schema" and _schema_unsupported(exc):
                state["mode"] = "json_object"
                continue
            raise
    raise RuntimeError("no se pudo llamar al LLM")


def fill_slide(brief: Brief, deck_title: str, outline_slides: list, slide, gathered, chat, by_name: dict,
               max_retries: int, state: dict, window_tokens: int = 0) -> FilledSlide:
    out = FilledSlide(index=slide.index, layout=slide.layout, purpose=slide.purpose, sources=list(slide.sources))
    m = by_name.get(slide.layout)
    if m is None:
        out.problems = ['El layout "%s" no esta en el menu.' % slide.layout]
        return out
    slots = fillable_slots(m)
    schema = build_slide_schema(slots)
    passages, dropped = pick_passages(slide.sources, gathered)
    if dropped:
        out.warnings.append("Se dejaron fuera %d pasajes por tamano; la diapositiva se redacta con el resto." % dropped)
    messages = build_slide_messages(brief, deck_title, outline_slides, slide, m, passages)
    max_tokens = min(2000, 200 + sum(d["max_chars"] for d in slots.values()) // 2)
    if window_tokens and sum(len(x["content"]) for x in messages) // 3 + max_tokens > window_tokens:
        out.problems = ["El prompt de esta diapositiva no cabe en la ventana del modelo (%d tokens)." % window_tokens]
        return out
    support = " ".join(p.text for p in passages) + " " + brief.tema + " " + brief.audiencia + " " + " ".join(brief.puntos)

    best = None    # (num_problemas, content, problems, warnings)
    total_calls = max_retries + 1
    for attempt in range(1, total_calls + 1):
        out.attempts = attempt
        try:
            res = _call(chat, messages, max_tokens, schema, state)
        except Exception as exc:
            msg = "Error al llamar al LLM: %s: %s" % (type(exc).__name__, str(exc)[:200])
            if best is None:
                best = (10 ** 6, {}, [msg], [])
            else:
                best[2].append(msg)
            break
        text = getattr(res, "text", "") or ""
        out.usage.append((getattr(res, "prompt_tokens", None), getattr(res, "completion_tokens", None),
                          getattr(res, "seconds", None)))
        data, err = parse_json(text)
        if err:
            problems, content = [err], {}
        else:
            problems, content = validate_slots(data, slots, m.get("items"))
        if best is None or len(problems) < best[0]:
            warns = (figure_warnings(content, support) + term_warnings(content, support)) if (content and passages) else []
            best = (len(problems), content, problems, warns)
        if not problems:
            break
        if attempt < total_calls:
            messages = messages + [{"role": "assistant", "content": text}, correction_message(problems)]

    _, out.content, out.problems, soft = best
    out.warnings.extend(soft)
    out.ok = not out.problems
    return out


def fill_all(brief: Brief, outline, gathered, chat, menu: list, max_retries: int = 2,
             workers: int = 3, window_tokens: int = 0) -> Filled:
    """outline es el Outline de app.outline. chat(messages, max_tokens=..., response_format=...) como ModelClients.chat."""
    by_name = {m["layout"]: m for m in menu}
    state = {"mode": "json_schema"}

    def one(slide):
        return fill_slide(brief, outline.deck_title, outline.slides, slide, gathered, chat, by_name,
                          max_retries, state, window_tokens)

    if workers > 1 and len(outline.slides) > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            slides = list(pool.map(one, outline.slides))
    else:
        slides = [one(s) for s in outline.slides]
    return Filled(slides=slides, schema_mode=state["mode"])


# ---------------------------------------------------------------- prueba suelta

def main(argv):
    import argparse

    ap = argparse.ArgumentParser(prog="python -m app.fill", description="Esquema (4b) y luego llenado de huecos (4c) con el LLM real.")
    ap.add_argument("archivos", nargs="*", help="archivos o una carpeta (opcional)")
    ap.add_argument("--tema", required=True)
    ap.add_argument("--audiencia", default="general")
    ap.add_argument("--slides", type=int, default=8)
    ap.add_argument("--idioma", default="espanol")
    ap.add_argument("--punto", action="append", default=[])
    ap.add_argument("--retries", type=int, default=2)
    ap.add_argument("--workers", type=int, default=3, help="diapositivas en paralelo")
    ap.add_argument("--limit", type=int, default=0, help="limite de contexto en caracteres (por defecto, el de la ventana)")
    ap.add_argument("--plantilla", default="", help="id de la template (python -m app.templates list); por defecto la de HPE")
    ap.add_argument("--json", action="store_true", help="imprime tambien el JSON completo")
    ap.add_argument("--show-prompt", metavar="N", type=int, default=0, help="imprime el prompt de la diapositiva N (sin pasajes)")
    args = ap.parse_args(argv[1:])
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    from app import outline as O
    from app.config import Settings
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

    brief = Brief(args.tema, args.audiencia, args.slides, args.idioma, args.punto)
    bad = brief.problems()
    if bad:
        print(" ".join(bad))
        return 1
    try:
        g = run(args.archivos, args.tema, args.punto, limit, clients.embed) if args.archivos else gather([], None, args.tema, args.punto, limit)
    except Exception as exc:
        print("Fallo al preparar el contexto:", type(exc).__name__, str(exc)[:300])
        return 2
    print("Contexto: modo %s, %d pasajes, %d caracteres" % (g.mode, len(g.passages), g.used_chars))
    for w in g.warnings:
        print("AVISO:", w)

    from app import templates
    menu = templates.get(args.plantilla).llm_menu()
    try:
        outline = O.generate(brief, g, clients.chat, menu, has_images=False, max_retries=args.retries, window_tokens=tokens)
    except (O.OutlineError, ValueError) as exc:
        print("Fallo el esquema:", exc)
        return 2
    print("\n[4b] Esquema: %d intento(s), %s, %d diapositivas" % (outline.attempts, "OK" if outline.ok else "CON PROBLEMAS", len(outline.slides)))
    for p in outline.problems:
        print("PROBLEMA:", p)
    if not outline.slides:
        return 3

    by_name = {m["layout"]: m for m in menu}
    if args.show_prompt:
        sl = next((s for s in outline.slides if s.index == args.show_prompt), None)
        if sl and sl.layout in by_name:
            passages, _ = pick_passages(sl.sources, g)
            msgs = build_slide_messages(brief, outline.deck_title, outline.slides, sl, by_name[sl.layout], passages)
            ctx = "\n\n".join(p.render() for p in passages)
            shown = msgs[1]["content"].replace(ctx, "[... %d pasajes ...]" % len(passages)) if passages else msgs[1]["content"]
            print("\n=== SYSTEM ===\n" + msgs[0]["content"] + "\n\n=== USER ===\n" + shown + "\n")

    filled = fill_all(brief, outline, g, clients.chat, menu, max_retries=args.retries, workers=args.workers, window_tokens=tokens)
    tin = sum((u[0] or 0) for s in filled.slides for u in s.usage)
    tout = sum((u[1] or 0) for s in filled.slides for u in s.usage)
    calls = sum(s.attempts for s in filled.slides)
    print("\n[4c] Llenado: %d llamadas, %d tokens de entrada, %d de salida | esquema: %s | %s"
          % (calls, tin, tout, filled.schema_mode, "TODO OK" if filled.ok else "CON PROBLEMAS"))
    print("\nTitulo: %s" % outline.deck_title)
    by_id = g.by_id
    for s in filled.slides:
        m = by_name.get(s.layout)
        print("\n%2d. %s | intentos: %d | %s" % (s.index, s.layout, s.attempts, "ok" if s.ok else "CON PROBLEMAS"))
        for name, v in s.content.items():
            lim = m["slots"][name]["max_chars"] if m and name in m["slots"] else 0
            if isinstance(v, list):
                print("    %s (%d/%d):" % (name, sum(len(x) for x in v), lim))
                for x in v:
                    print("       - %s" % x)
            else:
                print("    %s (%d/%d): %s" % (name, len(v), lim, v if v else "(vacio)"))
        for sid in s.sources:
            p = by_id.get(sid)
            if p:
                print("    fuente %s: %s | %s" % (sid, p.source, p.where))
        for p in s.problems:
            print("    PROBLEMA:", p)
        for w in s.warnings:
            print("    AVISO:", w)
    if args.json:
        print("\n" + json.dumps(filled.to_dict(), ensure_ascii=False, indent=1))
    return 0 if filled.ok else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv))
