"""Paso 4b: el esquema de la presentacion.

El LLM recibe el tema, la audiencia, el idioma, el numero de slides, los puntos
obligatorios, el menu de layouts y los pasajes del contexto (con su id). Devuelve
un JSON con, por cada slide: de que trata, que layout usa, las ideas clave, que
puntos obligatorios cubre y de que pasajes salio.

Todavia NO llena los huecos de cada layout (eso es el paso 4c). Aqui solo se decide
la estructura. El codigo valida la respuesta y, si algo esta mal, se la devuelve al
LLM con la lista de problemas para que la corrija (hasta max_retries veces).

Uso suelto, con los modelos reales (necesita las variables de entorno):
    python -m app.outline --tema "..." --audiencia "..." --slides 8 --idioma espanol \
        --punto "punto 1" --punto "punto 2" carpeta_o_archivos
"""
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

MENU_PATH = Path(__file__).parent / "data" / "llm_menu.json"
MIN_SLIDES, MAX_SLIDES = 3, 30
MAX_KEY_POINTS = 6
MAX_SOURCES = 8
ENUM_LIMIT = 400          # hasta aqui los ids de pasajes van como lista cerrada en el esquema
FIRST_ROLE, LAST_ROLE = "portada", "cierre"
NO_SOURCE_ROLES = {"portada", "cierre", "divisor", "agenda"}   # estas slides no necesitan citar pasajes
PLAIN_ROLE = "contenido"                       # listas simples: no pueden dominar el deck
PLAIN_SHARE = 0.4                              # maximo de diapositivas de contenido que pueden ser listas simples
SKIP_ROLES = {"portada", "cierre", "divisor", "agenda"}
KIND_LABEL = {"text": "texto", "bullets": "lista", "number": "cifra", "picture": "imagen"}


class OutlineError(Exception):
    """Error que no se arregla reintentando (red, prompt demasiado grande, etc.)."""


# ---------------------------------------------------------------- datos

@dataclass
class Brief:
    tema: str
    audiencia: str
    n_slides: int
    idioma: str
    puntos: list = field(default_factory=list)

    def problems(self) -> list:
        out = []
        if not self.tema.strip():
            out.append("Falta el tema.")
        if not MIN_SLIDES <= self.n_slides <= MAX_SLIDES:
            out.append("El numero de diapositivas debe estar entre %d y %d." % (MIN_SLIDES, MAX_SLIDES))
        if not self.idioma.strip():
            out.append("Falta el idioma.")
        return out


@dataclass
class SlideOutline:
    index: int                 # 1, 2, 3...
    purpose: str
    layout: str
    key_points: list
    points_covered: list       # numeros de los puntos obligatorios (1 = el primero)
    sources: list              # ids de pasajes, ej. "S12"


@dataclass
class Outline:
    deck_title: str = ""
    slides: list = field(default_factory=list)
    ok: bool = False
    attempts: int = 0
    problems: list = field(default_factory=list)   # lo que quedo mal despues del ultimo intento
    warnings: list = field(default_factory=list)   # avisos que no justifican reintentar
    usage: list = field(default_factory=list)      # (tokens_entrada, tokens_salida, segundos) por intento
    schema_mode: str = "json_schema"               # o "json_object" si el servidor no acepto el esquema
    raw: str = ""                                  # ultima respuesta cruda, para depurar

    def to_dict(self) -> dict:
        return {"deck_title": self.deck_title,
                "slides": [{"purpose": s.purpose, "layout": s.layout, "key_points": s.key_points,
                            "points_covered": s.points_covered, "sources": s.sources} for s in self.slides]}


# ---------------------------------------------------------------- menu

def load_menu(path=MENU_PATH, with_components: bool = True, base_layout: str = None) -> list:
    """Menu del template (llm_menu.json) mas los componentes visuales (app/components.py)."""
    menu = json.loads(Path(path).read_text(encoding="utf-8"))
    if with_components:
        from app import components
        for m in menu:      # las listas simples son la ultima opcion: el deck debe verse variado
            if m["role"] == PLAIN_ROLE:
                m["when_to_use"] = m["when_to_use"].rstrip(".") + ". Ultima opcion: usalo solo si ningun layout visual encaja"
        menu = components.with_takeaway(menu + components.menu_entries(base_layout or components.BASE_LAYOUT))
    return menu


def usable_layouts(menu: list, has_images: bool) -> list:
    """Sin imagenes subidas, se apagan los layouts que tienen un hueco de imagen."""
    if has_images:
        return list(menu)
    return [m for m in menu if not any(s["kind"] == "picture" for s in m["slots"].values())]


def columns_of(m: dict) -> int:
    """Columnas de un layout: cuantos huecos de lista tiene, si son 2 o mas. 0 si no es de columnas."""
    n = sum(1 for d in m["slots"].values() if d["kind"] == "bullets")
    return n if n >= 2 else 0


def menu_text(layouts: list) -> str:
    lines = []
    for m in layouts:
        it = m.get("items")
        if it:      # componente con elementos repetidos: se resume en vez de listar card_1_title, card_1_text...
            fields = ", ".join("%s (%s)" % (f, KIND_LABEL.get(m["slots"]["%s_1_%s" % (it["prefix"], f)]["kind"], "texto"))
                               for f in it["fields"])
            static = ", ".join("%s (%s)" % (k, KIND_LABEL.get(d["kind"], d["kind"])) for k, d in m["slots"].items()
                               if k != "takeaway" and not re.match(r"%s_\d+_" % re.escape(it["prefix"]), k))
            slots = "%s; de %d a %d elementos, cada uno con: %s" % (static, it["min"], it["max"], fields)
            extra = " key_points lleva una idea por elemento (entre %d y %d)." % (it["min"], it["max"])
        else:
            slots = ", ".join("%s (%s)" % (name, KIND_LABEL.get(d["kind"], d["kind"]))
                              for name, d in m["slots"].items() if name != "takeaway")
            cols = columns_of(m)
            extra = " Tiene %d columnas: key_points lleva EXACTAMENTE %d ideas, una por columna." % (cols, cols) if cols else ""
        lines.append("- %s [%s]: %s. Huecos: %s.%s" % (m["layout"], m["role"], m["when_to_use"].rstrip("."), slots, extra))
    return "\n".join(lines)


# ---------------------------------------------------------------- esquema JSON

def build_schema(n_slides: int, layout_names: list, passage_ids: list, n_points: int) -> dict:
    if not passage_ids:
        src_item = {"type": "string"}
    elif len(passage_ids) <= ENUM_LIMIT:
        src_item = {"type": "string", "enum": list(passage_ids)}
    else:
        src_item = {"type": "string", "pattern": "^S[0-9]+$"}
    slide = {
        "type": "object",
        "properties": {
            "purpose": {"type": "string"},
            "layout": {"type": "string", "enum": list(layout_names)},
            "key_points": {"type": "array", "items": {"type": "string"},
                           "minItems": 1, "maxItems": MAX_KEY_POINTS},
            "points_covered": {"type": "array",
                               "items": {"type": "integer", "minimum": 1, "maximum": max(n_points, 1)},
                               "maxItems": n_points},
            "sources": {"type": "array", "items": src_item,
                        "maxItems": MAX_SOURCES if passage_ids else 0},
        },
        "required": ["purpose", "layout", "key_points", "points_covered", "sources"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "deck_title": {"type": "string"},
            "slides": {"type": "array", "items": slide, "minItems": n_slides, "maxItems": n_slides},
        },
        "required": ["deck_title", "slides"],
        "additionalProperties": False,
    }


def response_format(schema: dict) -> dict:
    return {"type": "json_schema", "json_schema": {"name": "outline", "strict": True, "schema": schema}}


# ---------------------------------------------------------------- prompt

SYSTEM = ("Eres un disenador de presentaciones. Planeas el esquema de una presentacion: "
          "decides que dice cada diapositiva y que layout de la lista usa. "
          "Respondes SOLO con un objeto JSON, sin texto antes ni despues.")

SHAPE = """Formato de respuesta (JSON):
{"deck_title": "titulo de la presentacion",
 "slides": [
   {"purpose": "de que trata esta diapositiva, en una frase",
    "layout": "nombre exacto de un layout de la lista",
    "key_points": ["idea corta", "..."],
    "points_covered": [numeros de los puntos obligatorios que cubre, o []],
    "sources": ["ids de los pasajes en que se basa, ej. S12"]}
 ]}"""


def build_messages(brief: Brief, gathered, layouts: list) -> list:
    puntos = "\n".join("%d. %s" % (i, p) for i, p in enumerate(brief.puntos, 1)) or "(ninguno)"
    if gathered.mode == "none":
        ctx_rule = "No hay pasajes de contexto: usa solo conocimiento general, deja \"sources\" vacio y no inventes cifras."
        ctx_block = "(sin contexto)"
    else:
        extra = " Son fragmentos seleccionados, no el documento completo." if gathered.mode == "search" else ""
        ctx_rule = ("Basa cada diapositiva de contenido en los pasajes y cita sus ids en \"sources\". "
                    "No uses ids que no existan. No inventes datos ni cifras que no esten en los pasajes." + extra)
        ctx_block = gathered.render()
    middle_hint = "Si hay 8 diapositivas o mas, puedes usar un divisor para separar secciones. " if brief.n_slides >= 8 else ""
    user = f"""Planea una presentacion.

Tema: {brief.tema}
Audiencia: {brief.audiencia or "general"}
Idioma de todo el texto: {brief.idioma}
Numero EXACTO de diapositivas: {brief.n_slides} (la portada y el cierre cuentan)

Puntos obligatorios (cada uno debe quedar cubierto por al menos una diapositiva):
{puntos}

Reglas:
1. La primera diapositiva usa un layout de rol "portada" y la ultima uno de rol "cierre". Ninguna otra los usa.
2. Elige para cada diapositiva el layout que mejor encaje con su contenido, segun "Cuando usarlo". Varia los layouts: no repitas el mismo en diapositivas seguidas sin motivo. El deck debe verse visual y variado: prefiere los layouts visuales (Cards, Steps, Timeline, Compare, Hub, Layers, los de columnas con encabezados) y deja los de rol "contenido" para cuando nada visual encaje, como maximo {int(PLAIN_SHARE * 100)}% de las diapositivas de contenido. Big Numbers y Chart solo si los pasajes traen cifras reales. {middle_hint}
3. {ctx_rule}
4. "key_points" son ideas cortas, no parrafos: entre 1 y {MAX_KEY_POINTS}, segun el layout: un item por elemento de la agenda, y en los layouts de columnas exactamente una idea por columna (el menu indica cuantas).
5. En "points_covered" pon el numero de cada punto obligatorio que la diapositiva cubre.
6. Sigue un hilo: contexto o problema, desarrollo, conclusion o siguientes pasos.

Layouts disponibles (nombre [rol]: cuando usarlo. Huecos):
{menu_text(layouts)}

{SHAPE}

Contexto (pasajes con su id):
{ctx_block}

Ahora responde con el JSON de las {brief.n_slides} diapositivas."""
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def correction_message(problems: list) -> dict:
    lines = "\n".join("- " + p for p in problems)
    return {"role": "user", "content": "Tu respuesta tiene estos problemas:\n%s\n\n"
                                       "Devuelve el JSON completo corregido, con las mismas reglas." % lines}


# ---------------------------------------------------------------- validacion

def parse_json(text: str):
    """Regresa (dato, error). Tolera que el modelo envuelva el JSON en ```."""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        return json.loads(t), ""
    except ValueError as exc:
        return None, "La respuesta no es JSON valido (%s)." % str(exc)[:80]


def validate(data, brief: Brief, layouts: list, passage_ids: list, mode: str):
    """Regresa (problemas, avisos). Problemas disparan un reintento; avisos no."""
    problems, warnings = [], []
    if not isinstance(data, dict) or not isinstance(data.get("slides"), list):
        return ['Falta la lista "slides".'], warnings
    by_name = {m["layout"]: m for m in layouts}
    ids = set(passage_ids)
    slides = data["slides"]
    n = brief.n_slides
    if len(slides) != n:
        problems.append("Hay %d diapositivas y se pidieron exactamente %d." % (len(slides), n))
    if not str(data.get("deck_title", "")).strip():
        problems.append('Falta "deck_title".')

    covered = set()
    for i, s in enumerate(slides, 1):
        if not isinstance(s, dict):
            problems.append("La diapositiva %d no es un objeto." % i)
            continue
        name = s.get("layout")
        m = by_name.get(name)
        if m is None:
            problems.append("La diapositiva %d usa el layout \"%s\", que no esta en la lista." % (i, name))
            role = None
        else:
            role = m["role"]
            if i == 1 and role != FIRST_ROLE:
                problems.append("La diapositiva 1 debe usar un layout de rol portada, usaste \"%s\" (%s)." % (name, role))
            elif i == len(slides) and i > 1 and role != LAST_ROLE:
                problems.append("La ultima diapositiva debe usar un layout de rol cierre, usaste \"%s\" (%s)." % (name, role))
            elif 1 < i < len(slides) and role in (FIRST_ROLE, LAST_ROLE):
                problems.append("La diapositiva %d usa \"%s\" (rol %s), que solo va al inicio o al final." % (i, name, role))
        if not str(s.get("purpose", "")).strip():
            problems.append('La diapositiva %d no tiene "purpose".' % i)
        kp = s.get("key_points")
        if not isinstance(kp, list) or not kp or not all(isinstance(x, str) and x.strip() for x in kp):
            problems.append('La diapositiva %d necesita "key_points" con 1 a %d textos no vacios.' % (i, MAX_KEY_POINTS))
        elif len(kp) > MAX_KEY_POINTS:
            problems.append("La diapositiva %d tiene %d key_points, el maximo es %d." % (i, len(kp), MAX_KEY_POINTS))
        elif m is not None and role == "agenda":
            item_slots = [d for k, d in m["slots"].items() if k != "title"]
            need, most = sum(1 for d in item_slots if d.get("required")), len(item_slots)
            if not need <= len(kp) <= most:
                problems.append("La agenda (diapositiva %d) lleva entre %d y %d elementos en key_points, tiene %d."
                                % (i, need, most, len(kp)))
        elif m is not None and m.get("items") and not m["items"]["min"] <= len(kp) <= m["items"]["max"]:
            problems.append('La diapositiva %d usa "%s": "key_points" debe tener entre %d y %d ideas (una por elemento), tiene %d.'
                            % (i, name, m["items"]["min"], m["items"]["max"], len(kp)))
        elif m is not None and columns_of(m) and len(kp) != columns_of(m):
            problems.append('La diapositiva %d usa "%s", que tiene %d columnas: "key_points" debe tener exactamente %d ideas (una por columna), tiene %d.'
                            % (i, name, columns_of(m), columns_of(m), len(kp)))
        src = s.get("sources")
        if not isinstance(src, list):
            problems.append('La diapositiva %d necesita "sources" (puede ser lista vacia).' % i)
        else:
            bad = [x for x in src if x not in ids]
            if bad:
                problems.append("La diapositiva %d cita ids que no existen: %s." % (i, ", ".join(map(str, bad[:5]))))
            if mode != "none" and not src and role not in NO_SOURCE_ROLES and role is not None:
                problems.append("La diapositiva %d es de contenido y no cita ningun pasaje en \"sources\"." % i)
        pc = s.get("points_covered")
        if not isinstance(pc, list) or not all(isinstance(x, int) for x in pc):
            problems.append('La diapositiva %d necesita "points_covered" como lista de numeros.' % i)
        else:
            out_of_range = [x for x in pc if not 1 <= x <= len(brief.puntos)]
            if out_of_range:
                problems.append("La diapositiva %d cita puntos que no existen: %s." % (i, out_of_range))
            covered.update(x for x in pc if 1 <= x <= len(brief.puntos))

    for k, texto in enumerate(brief.puntos, 1):
        if k not in covered:
            problems.append("Ninguna diapositiva cubre el punto obligatorio %d: \"%s\"." % (k, texto))

    body = [by_name.get(s.get("layout")) for s in slides[1:-1] if isinstance(s, dict)]
    body = [m for m in body if m is not None and m["role"] not in SKIP_ROLES]
    plain = sum(1 for m in body if m["role"] == PLAIN_ROLE)
    allowed = max(1, int(len(body) * PLAIN_SHARE))
    if len(body) >= 3 and plain > allowed:
        visual = [m["layout"] for m in layouts if m["role"] not in SKIP_ROLES and m["role"] != PLAIN_ROLE
                  and m["layout"] not in ("Big Numbers", "Chart")]
        problems.append("%d de %d diapositivas de contenido usan listas simples (rol contenido) y el maximo es %d. "
                        "Cambia algunas a layouts visuales: %s. (Big Numbers y Chart solo si hay cifras reales.)"
                        % (plain, len(body), allowed, ", ".join(visual)))

    # avisos suaves (no justifican otra llamada al LLM)
    names = [s.get("layout") for s in slides if isinstance(s, dict)]
    middle = names[1:-1]
    for name in set(middle):
        if len(middle) >= 5 and middle.count(name) > len(middle) / 2:
            warnings.append("El layout \"%s\" se usa en %d de %d diapositivas intermedias." % (name, middle.count(name), len(middle)))
    for i in range(1, len(names)):
        r1, r2 = by_name.get(names[i - 1]), by_name.get(names[i])
        if names[i] == names[i - 1] and r1 and r1["role"] not in ("contenido",):
            warnings.append("Las diapositivas %d y %d usan el mismo layout (%s)." % (i, i + 1, names[i]))
    return problems, warnings


def to_outline(data: dict) -> tuple:
    slides = []
    for i, s in enumerate(data.get("slides", []), 1):
        if not isinstance(s, dict):
            continue
        slides.append(SlideOutline(
            index=i, purpose=str(s.get("purpose", "")).strip(), layout=str(s.get("layout", "")),
            key_points=[str(x).strip() for x in s.get("key_points", []) if isinstance(x, str)],
            points_covered=[x for x in s.get("points_covered", []) if isinstance(x, int)],
            sources=[x for x in s.get("sources", []) if isinstance(x, str)]))
    return str(data.get("deck_title", "")).strip(), slides


# ---------------------------------------------------------------- orquestacion

def _schema_unsupported(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(w in msg for w in ("response_format", "json_schema", "guided", "schema", "grammar")) and "400" in msg


def generate(brief: Brief, gathered, chat, menu: list, has_images: bool = False,
             max_retries: int = 2, window_tokens: int = 0) -> Outline:
    """chat(messages, max_tokens=..., response_format=...) debe regresar algo con .text
    (y opcionalmente .prompt_tokens, .completion_tokens, .seconds), como ModelClients.chat."""
    bad = brief.problems()
    if bad:
        raise ValueError(" ".join(bad))
    layouts = usable_layouts(menu, has_images)
    passage_ids = [p.id for p in gathered.passages]
    schema = build_schema(brief.n_slides, [m["layout"] for m in layouts], passage_ids, len(brief.puntos))
    rf = response_format(schema)
    messages = build_messages(brief, gathered, layouts)
    max_tokens = min(6000, 300 + 170 * brief.n_slides)
    if window_tokens:
        est_in = sum(len(m["content"]) for m in messages) // 3     # 3 caracteres por token, conservador
        if est_in + max_tokens > window_tokens:
            raise OutlineError("El prompt (~%d tokens) mas la respuesta (%d) no caben en la ventana de %d tokens. "
                               "Baja el limite de contexto o el numero de diapositivas."
                               % (est_in, max_tokens, window_tokens))

    result = Outline()
    best = None   # (num_problemas, deck_title, slides, problems, warnings, raw)
    total_calls = max_retries + 1
    for attempt in range(1, total_calls + 1):
        result.attempts = attempt
        try:
            res = chat(messages, max_tokens=max_tokens, response_format=rf)
        except Exception as exc:
            if rf["type"] == "json_schema" and _schema_unsupported(exc):
                rf = {"type": "json_object"}          # el servidor no acepta el esquema: JSON libre
                result.schema_mode = "json_object"
                result.warnings.append("El servidor no acepto el esquema estricto; se uso JSON libre y se valida en codigo.")
                try:
                    res = chat(messages, max_tokens=max_tokens, response_format=rf)
                except Exception as exc2:
                    raise OutlineError("%s: %s" % (type(exc2).__name__, str(exc2)[:300])) from exc2
            else:
                raise OutlineError("%s: %s" % (type(exc).__name__, str(exc)[:300])) from exc
        text = getattr(res, "text", "") or ""
        result.raw = text
        result.usage.append((getattr(res, "prompt_tokens", None), getattr(res, "completion_tokens", None),
                             getattr(res, "seconds", None)))
        data, err = parse_json(text)
        if err:
            problems, warnings, title, slides = [err], [], "", []
        else:
            problems, warnings = validate(data, brief, layouts, passage_ids, gathered.mode)
            title, slides = to_outline(data) if isinstance(data, dict) else ("", [])
        if best is None or len(problems) < best[0]:
            best = (len(problems), title, slides, problems, warnings, text)
        if not problems:
            break
        if attempt < total_calls:
            messages = messages + [{"role": "assistant", "content": text}, correction_message(problems)]

    _, result.deck_title, result.slides, result.problems, soft, result.raw = best
    result.warnings.extend(soft)
    result.ok = not result.problems
    return result


# ---------------------------------------------------------------- prueba suelta

def main(argv):
    import argparse

    ap = argparse.ArgumentParser(prog="python -m app.outline", description="Genera el esquema con el LLM real.")
    ap.add_argument("archivos", nargs="*", help="archivos o una carpeta (opcional)")
    ap.add_argument("--tema", required=True)
    ap.add_argument("--audiencia", default="general")
    ap.add_argument("--slides", type=int, default=8)
    ap.add_argument("--idioma", default="espanol")
    ap.add_argument("--punto", action="append", default=[])
    ap.add_argument("--retries", type=int, default=2)
    ap.add_argument("--imagenes", action="store_true", help="permite layouts con imagen")
    ap.add_argument("--limit", type=int, default=0, help="limite de contexto en caracteres (por defecto, el de la ventana)")
    ap.add_argument("--plantilla", default="", help="id de la template (python -m app.templates list); por defecto la de HPE")
    ap.add_argument("--json", action="store_true", help="imprime tambien el JSON completo")
    ap.add_argument("--show-prompt", action="store_true", help="imprime el prompt sin los pasajes")
    args = ap.parse_args(argv[1:])
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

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
        if args.archivos:
            g = run(args.archivos, args.tema, args.punto, limit, clients.embed)
        else:
            g = gather([], None, args.tema, args.punto, limit)
    except Exception as exc:
        print("Fallo al preparar el contexto:", type(exc).__name__, str(exc)[:300])
        return 2
    print("Contexto: modo %s, %d pasajes, %d caracteres" % (g.mode, len(g.passages), g.used_chars))
    for w in g.warnings:
        print("AVISO:", w)

    from app import templates
    menu = templates.get(args.plantilla).llm_menu()
    if args.show_prompt:
        msgs = build_messages(brief, g, usable_layouts(menu, args.imagenes))
        shown = msgs[1]["content"].replace(g.render(), "[... %d pasajes ...]" % len(g.passages)) if g.passages else msgs[1]["content"]
        print("\n=== SYSTEM ===\n" + msgs[0]["content"] + "\n\n=== USER ===\n" + shown + "\n")
    try:
        out = generate(brief, g, clients.chat, menu, has_images=args.imagenes,
                       max_retries=args.retries, window_tokens=tokens)
    except (OutlineError, ValueError) as exc:
        print("Fallo:", exc)
        return 2

    by_id = g.by_id
    print("\nIntentos: %d | modo de esquema: %s | %s" % (out.attempts, out.schema_mode,
          "OK" if out.ok else "CON PROBLEMAS"))
    for k, (pt, ct, sec) in enumerate(out.usage, 1):
        print("  intento %d: %s tokens de entrada, %s de salida, %.1f s" % (k, pt, ct, sec or 0))
    for p in out.problems:
        print("PROBLEMA:", p)
    for w in out.warnings:
        print("AVISO:", w)
    print("\nTitulo: %s" % out.deck_title)
    for s in out.slides:
        print("\n%2d. %s" % (s.index, s.layout))
        print("    %s" % s.purpose)
        for kp in s.key_points:
            print("     - %s" % kp)
        if s.points_covered:
            print("    cubre puntos: %s" % s.points_covered)
        for sid in s.sources:
            p = by_id.get(sid)
            print("    fuente %s: %s" % (sid, ("%s | %s" % (p.source, p.where)) if p else "(no existe)"))
    if args.json:
        print("\n" + json.dumps(out.to_dict(), ensure_ascii=False, indent=1))
    return 0 if out.ok else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv))
