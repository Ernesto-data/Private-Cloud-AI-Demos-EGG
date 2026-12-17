"""Paso 3b: partir el texto limpio en chunks para buscar por significado.

Recibe lo que devuelve app.ingest (Parsed) y entrega una lista de Chunk.
Cada Chunk lleva su texto y de donde salio ("p. 7" o el titulo de la seccion).

Reglas:
- Un chunk nunca cruza de una pieza a otra, asi el "donde" siempre es exacto.
- Se corta en limites de parrafo y de frase, nunca a media palabra (salvo una
  "frase" gigante sin puntos, que se parte en espacios).
- Cada chunk repite al inicio las ultimas frases del anterior (traslape), para
  que una idea que cae justo en el corte no se pierda.
- Un sobrante muy chico al final de una pieza se pega al chunk anterior.

Uso suelto, para probar un archivo:
    python -m app.chunk ruta/al/archivo.pdf
"""
import re
import statistics
import sys
from dataclasses import dataclass

from app.ingest import Parsed, read_file

TARGET = 1000    # tamano buscado por chunk, en caracteres (unos 250 tokens)
MAX_UNIT = 1400  # una frase o parrafo mas largo que esto se parte
MIN_TAIL = 300   # un sobrante menor a esto se pega al chunk anterior
OVERLAP = 180    # traslape maximo con el chunk anterior, en caracteres

# Fin de frase: punto, ? o ! seguido de espacio y algo que parece inicio de frase
SENT_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[¿¡])")


@dataclass
class Chunk:
    id: int
    source: str   # nombre del archivo
    where: str    # "p. 7" o titulo de la seccion
    text: str     # texto del chunk (ya incluye el traslape al inicio)


def _split_long(text: str, limit: int) -> list[str]:
    """Parte un texto sin buenos cortes en trozos <= limit, cortando en espacios."""
    out = []
    while len(text) > limit:
        cut = text.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        out.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        out.append(text)
    return out


def _units(text: str) -> list[str]:
    """Parrafos; los que pasan de MAX_UNIT se parten en frases."""
    units = []
    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if not block:
            continue
        if len(block) <= MAX_UNIT:
            units.append(block)
            continue
        for sent in SENT_END.split(block):
            sent = sent.strip()
            if not sent:
                continue
            units.extend(_split_long(sent, MAX_UNIT) if len(sent) > MAX_UNIT else [sent])
    return units


def _tail(text: str, size: int) -> str:
    """Final del texto (hasta `size` caracteres) que empieza en inicio de frase."""
    if len(text) <= size:
        return ""
    window = text[-size:]
    m = SENT_END.search(window)
    if m:
        return window[m.end():].strip()
    # sin frase completa dentro de la ventana: no se traslapa, mejor que cortar a media frase
    return ""


def _chunk_piece(text: str) -> list[str]:
    """Parte el texto de UNA pieza en chunks con traslape."""
    units = _units(text)
    # Cada item: [traslape, cuerpo]. El cuerpo es lo nuevo; el traslape viene del anterior.
    items: list[list[str]] = []
    overlap, body = "", ""
    for u in units:
        if body and len(overlap) + len(body) + len(u) + 2 > TARGET:
            items.append([overlap, body])
            overlap, body = _tail(body, OVERLAP), ""
        body = (body + "\n\n" + u) if body else u
    if body:
        items.append([overlap, body])
    # sobrante chico al final: se pega al anterior (sin repetir su traslape)
    if len(items) > 1 and len(items[-1][1]) < MIN_TAIL:
        _, last = items.pop()
        items[-1][1] += "\n\n" + last
    return [((o + "\n\n" + b) if o else b) for o, b in items]


def chunk_parsed(parsed: Parsed) -> list[Chunk]:
    chunks: list[Chunk] = []
    for piece in parsed.pieces:
        for text in _chunk_piece(piece.text):
            chunks.append(Chunk(id=len(chunks), source=parsed.name, where=piece.where, text=text))
    return chunks


# ---------------------------------------------------------------- prueba suelta

def main(argv):
    if len(argv) < 2:
        print("Uso: python -m app.chunk archivo.pdf|archivo.docx")
        return 1
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parsed = read_file(argv[1])
    chunks = chunk_parsed(parsed)
    if not chunks:
        print("No salio texto.")
        return 1
    sizes = [len(c.text) for c in chunks]
    print("Archivo:", parsed.name)
    print("Chunks:", len(chunks), "| caracteres por chunk: min", min(sizes),
          "mediana", int(statistics.median(sizes)), "max", max(sizes))
    print("Total de tokens a embeber (aprox):", sum(sizes) // 4)
    big = [c for c in chunks if len(c.text) > MAX_UNIT + OVERLAP + 50]
    print("Chunks demasiado grandes:", len(big))

    mid = len(chunks) // 2
    print("\n=== chunk %d (%s), %d caracteres ===" % (chunks[mid].id, chunks[mid].where, len(chunks[mid].text)))
    print(chunks[mid].text)
    print("\n=== FINAL del chunk %d ===" % chunks[mid].id)
    print("..." + chunks[mid].text[-250:])
    nxt = chunks[mid + 1]
    print("\n=== INICIO del chunk %d (%s): debe repetir el final de arriba ===" % (nxt.id, nxt.where))
    print(nxt.text[:250] + "...")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
