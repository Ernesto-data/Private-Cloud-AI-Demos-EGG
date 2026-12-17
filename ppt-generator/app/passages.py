"""Paso 4a: del contexto subido a los "pasajes" que ve el LLM.

Cada pasaje lleva un id ("S3") que el LLM debe citar en cada diapositiva. Asi, al
final, sabemos de que parte del contexto salio cada cosa.

Dos modos, segun el tamano del contexto:
  - "full":   todo cabe en el prompt. Se manda COMPLETO, partido por paginas o
              secciones (no por chunks, porque los chunks traslapan y repetirian texto).
  - "search": no cabe. Se buscan los chunks mas parecidos al tema y a cada punto
              obligatorio, y se llena el presupuesto turnandose entre las consultas.
  - "none":   no subieron contexto. El LLM solo tiene el tema (se avisa).

Ademas se revisa que el contexto hable del tema y de cada punto obligatorio.
Si el mejor puntaje es menor a NO_MATCH_BELOW, se agrega un aviso.
"""
from dataclasses import dataclass, field

from app.chunk import _split_long

NO_MATCH_BELOW = 0.40   # medido con BGE-M3 (ver context_routes.py)
MAX_PASSAGE = 3000      # una pagina o seccion mas larga que esto se parte
MIN_PASSAGE = 120       # en modo busqueda se ignoran chunks mas chicos (un titulo suelto, un pie)
SEARCH_DEPTH = 60       # cuantos resultados se piden por consulta en modo busqueda


@dataclass
class Passage:
    id: str          # "S3"
    source: str      # nombre del archivo
    where: str       # "p. 7" o titulo de la seccion
    text: str
    score: float | None = None   # mejor puntaje con el que salio (solo en modo busqueda)

    def render(self) -> str:
        return "[%s] %s | %s\n%s" % (self.id, self.source, self.where, self.text)


@dataclass
class Gathered:
    mode: str                                   # "full", "search" o "none"
    passages: list = field(default_factory=list)
    total_chars: int = 0                        # tamano de TODO el contexto
    used_chars: int = 0                         # lo que realmente se manda
    limit_chars: int = 0
    warnings: list = field(default_factory=list)
    scores: dict = field(default_factory=dict)  # consulta -> mejor puntaje

    def render(self) -> str:
        return "\n\n".join(p.render() for p in self.passages)

    @property
    def by_id(self) -> dict:
        return {p.id: p for p in self.passages}


# ---------------------------------------------------------------- piezas chicas

def split_text(text: str, max_chars: int = MAX_PASSAGE) -> list:
    """Parte un texto en trozos <= max_chars, cortando en parrafos (o en espacios
    si un parrafo solo ya es mas largo que el limite)."""
    out, cur = [], ""
    for para in [p.strip() for p in text.split("\n\n") if p.strip()]:
        if len(para) > max_chars:
            if cur:
                out.append(cur)
                cur = ""
            out.extend(_split_long(para, max_chars))
        elif cur and len(cur) + len(para) + 2 > max_chars:
            out.append(cur)
            cur = para
        else:
            cur = (cur + "\n\n" + para) if cur else para
    if cur:
        out.append(cur)
    return out


def passages_from_parsed(parsed_list: list) -> list:
    """Todo el texto, en orden, partido en pasajes S1, S2, S3..."""
    out = []
    for parsed in parsed_list:
        for piece in parsed.pieces:
            for text in split_text(piece.text):
                out.append(Passage("S%d" % (len(out) + 1), parsed.name, piece.where, text))
    return out


def _cost(p: Passage) -> int:
    return len(p.render()) + 2   # +2 por el salto de linea doble entre pasajes


# ---------------------------------------------------------------- revisar cobertura

def _low_score_warnings(scores: dict, no_match_below: float) -> list:
    return ["Casi no hay nada sobre \"%s\" en tus archivos (mejor puntaje %.2f). "
            "Esa parte saldra sin sustento del contexto." % (q, best)
            for q, best in scores.items() if best < no_match_below]


def _check_coverage(index, queries: list, no_match_below: float):
    """Modo full: mejor puntaje de cada consulta contra el contexto. Regresa (puntajes, avisos)."""
    scores, warnings = {}, []
    for q in queries:
        try:
            scores[q] = index.search(q, k=1)[0].score
        except Exception as exc:   # un fallo de red aqui no debe tumbar la generacion
            warnings.append("No pude revisar si el contexto habla de \"%s\" (%s)." % (q, type(exc).__name__))
    return scores, warnings + _low_score_warnings(scores, no_match_below)


# ---------------------------------------------------------------- modo busqueda

def _search_select(index, queries: list, limit_chars: int):
    """Llena el presupuesto turnandose entre consultas: el mejor de cada una,
    luego el segundo mejor de cada una, etc. Asi ningun punto se queda sin chunks."""
    depth = min(SEARCH_DEPTH, len(index.chunks))
    ranked = [index.search(q, k=depth) for q in queries]
    chosen, seen, used = {}, set(), 0
    for rank in range(depth):
        for hits in ranked:
            if rank >= len(hits):
                continue
            hit = hits[rank]
            c = hit.chunk
            if c.id in seen or len(c.text) < MIN_PASSAGE:
                continue
            p = Passage("S%d" % c.id, c.source, c.where, c.text, hit.score)
            if used + _cost(p) > limit_chars:
                continue    # este no cabe; quiza uno mas corto si
            seen.add(c.id)
            chosen[c.id] = p
            used += _cost(p)
    scores = {q: hits[0].score for q, hits in zip(queries, ranked) if hits}
    # en el orden del documento, para que el LLM lea algo coherente
    return [chosen[i] for i in sorted(chosen)], scores


# ---------------------------------------------------------------- entrada

def gather(parsed_list: list, index, tema: str, puntos: list, limit_chars: int,
           no_match_below: float = NO_MATCH_BELOW) -> Gathered:
    """Decide cuanto contexto mandar y arma los pasajes.

    parsed_list: lo que regreso app.ingest (uno por archivo).
    index: el VectorIndex de esos mismos archivos (None si no hay contexto).
    puntos: los puntos obligatorios, uno por elemento.
    """
    if not parsed_list:
        return Gathered(mode="none", limit_chars=limit_chars, warnings=[
            "No subiste contexto. La presentacion saldra solo con lo que el modelo sabe del tema, "
            "y puede inventar datos."])

    everything = passages_from_parsed(parsed_list)
    total = sum(_cost(p) for p in everything)
    queries = [q.strip() for q in [tema] + list(puntos) if q and q.strip()]

    if total <= limit_chars:
        g = Gathered(mode="full", passages=everything, total_chars=total, used_chars=total,
                     limit_chars=limit_chars)
        if index is not None and queries:
            g.scores, g.warnings = _check_coverage(index, queries, no_match_below)
        return g

    if index is None:
        raise ValueError("El contexto no cabe completo (%d caracteres, limite %d) y falta el indice para buscar."
                         % (total, limit_chars))
    if not queries:
        raise ValueError("El contexto es grande: escribe un tema para saber que buscar.")
    chosen, scores = _search_select(index, queries, limit_chars)
    g = Gathered(mode="search", passages=chosen, total_chars=total,
                 used_chars=sum(_cost(p) for p in chosen), limit_chars=limit_chars,
                 scores=scores, warnings=_low_score_warnings(scores, no_match_below))
    g.warnings.insert(0, "El contexto es grande (%d caracteres). Solo se manda lo mas relacionado "
                         "al tema y a tus puntos (%d caracteres)." % (total, g.used_chars))
    return g


# ---------------------------------------------------------------- prueba suelta

SUPPORTED = (".pdf", ".docx", ".txt", ".md")


def expand_paths(paths: list) -> list:
    """Acepta archivos y carpetas. De una carpeta toma los archivos soportados (sin subcarpetas)."""
    from pathlib import Path
    out = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            out.extend(sorted(f for f in p.iterdir() if f.is_file() and f.suffix.lower() in SUPPORTED))
        else:
            out.append(p)
    return out


SUPPORTED = {".pdf", ".docx", ".txt", ".md"}


def expand_paths(paths: list) -> list:
    """Cada ruta puede ser un archivo o una carpeta (se toman sus archivos soportados)."""
    from pathlib import Path
    out = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            out.extend(sorted(f for f in p.iterdir() if f.is_file() and f.suffix.lower() in SUPPORTED))
        else:
            out.append(p)
    return out


def run(files: list, tema: str, puntos: list, limit: int, embed, no_match_below: float = NO_MATCH_BELOW) -> Gathered:
    """Lee archivos, arma el indice y junta los pasajes. Separado de main() para poder probarlo."""
    from app.chunk import chunk_parsed
    from app.index import VectorIndex
    from app.ingest import read_file

    parsed_list = [read_file(f) for f in expand_paths(files)]
    chunks = []
    for p in parsed_list:
        chunks.extend(chunk_parsed(p))
    for i, c in enumerate(chunks):
        c.id = i
    index = VectorIndex.build(chunks, embed) if chunks else None
    return gather(parsed_list, index, tema, puntos, limit, no_match_below)


def main(argv):
    import argparse
    import sys

    ap = argparse.ArgumentParser(prog="python -m app.passages",
                                 description="Muestra que contexto se le mandaria al LLM.")
    ap.add_argument("archivos", nargs="*", help="archivos PDF, DOCX, TXT o MD, o una carpeta con ellos")
    ap.add_argument("--tema", required=True)
    ap.add_argument("--punto", action="append", default=[], help="punto obligatorio (repite la opcion)")
    ap.add_argument("--limit", type=int, default=0,
                    help="limite en caracteres. Sin esto se calcula con la ventana del LLM. "
                         "Ponle uno chico (ej. 5000) para forzar el modo busqueda")
    args = ap.parse_args(argv[1:])
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    from app.config import Settings
    from app.llm import ModelClients
    settings = Settings.from_env()
    if settings.missing:
        print("Faltan variables de entorno: " + ", ".join(settings.missing))
        return 1
    found = expand_paths(args.archivos)
    if not found:
        print("No encontre archivos PDF, DOCX, TXT o MD en: " + " ".join(args.archivos or ["(nada)"]))
        return 1
    print("Archivos (%d): %s" % (len(found), ", ".join(f.name for f in found)))
    clients = ModelClients(settings)
    tokens, origin = clients.window()
    limit = args.limit or clients.context_chars()
    print("Ventana del LLM: %d tokens (%s) -> limite de contexto %d caracteres%s"
          % (tokens, origin, limit, " (forzado con --limit)" if args.limit else ""))
    if origin == "respaldo":
        print("  No se pudo detectar la ventana: %s" % (clients.window_note or "sin detalle"))
    try:
        g = run(args.archivos, args.tema, args.punto, limit, clients.embed)
    except Exception as exc:
        print("Fallo:", type(exc).__name__, str(exc)[:300])
        return 2

    print("Modo: %s | contexto total %d caracteres | se mandan %d | limite %d"
          % (g.mode, g.total_chars, g.used_chars, g.limit_chars))
    for q, s in g.scores.items():
        print("  puntaje %.2f  %s" % (s, q))
    for w in g.warnings:
        print("AVISO:", w)
    print("\nPasajes (%d):" % len(g.passages))
    for p in g.passages:
        sc = "" if p.score is None else "  puntaje %.2f" % p.score
        print("  [%s] %s | %s | %d chars%s" % (p.id, p.source, p.where, len(p.text), sc))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main(sys.argv))
