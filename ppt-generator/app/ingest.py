"""Paso 3a: leer un PDF o un Word y devolver el texto limpio.

Esta capa solo extrae y limpia. No parte el texto en chunks ni usa modelos:
eso es el paso 3b (chunks) y 3c (embeddings).

El resultado es una lista de Piece. Cada Piece lleva su texto y de donde salio
("p. 7" en un PDF, el titulo de la seccion en un Word). Mas adelante ese "donde"
sirve para citar de que parte del documento salio cada dato.

Uso suelto, para probar un archivo:
    python -m app.ingest ruta/al/archivo.pdf
"""
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from pypdf import PdfReader

# Titulos que marcan donde empiezan las referencias (ya no sirven de contexto)
REF_TITLES = {"references", "bibliography", "referencias", "bibliografia", "bibliografía"}
# Una linea de numero de pagina suelto: "12", "Page 3 of 10", "Pagina 4"
PAGE_NUM = re.compile(r"^(?:(?:page|pagina|página)\s*)?\d{1,4}(?:\s*(?:of|de|/)\s*\d{1,4})?$", re.I)
# Titulo de seccion: "4.1.1 Sparse" o "1 INTRODUCTION"
HEADING = re.compile(r"^(?:\d+(?:\.\d+)+\.?\s+[A-Z]|\d+\.?\s+[A-Z][A-Z ,&-]{3,}$)")


@dataclass
class Piece:
    where: str   # "p. 7" o el titulo de la seccion
    text: str


@dataclass
class Parsed:
    name: str
    pieces: list = field(default_factory=list)
    notes: list = field(default_factory=list)   # avisos para mostrarle al usuario

    @property
    def chars(self) -> int:
        return sum(len(p.text) for p in self.pieces)


# ---------------------------------------------------------------- PDF

def _key(line: str) -> str:
    """Forma comparable de una linea: sin digitos ni espacios. Sirve para
    reconocer el mismo encabezado aunque cambie el numero de pagina."""
    return re.sub(r"[\d\s]+", "", line).lower()


def _ends_sentence(text: str) -> bool:
    return text.rstrip().endswith((".", "!", "?", ":", ";"))


def _join(cur: str, line: str) -> str:
    if not cur:
        return line
    # palabra cortada con guion al final de renglon: "trans-" + "former"
    if cur.endswith("-") and line[:1].islower():
        return cur[:-1] + line
    return cur + " " + line


def _paragraphs(lines: list) -> list:
    """Une los renglones de una pagina en parrafos.

    Un renglon cierra parrafo si termina en punto (o similar) y es notablemente
    mas corto que los renglones normales de la pagina. Un titulo numerado
    tambien abre parrafo nuevo.
    """
    if not lines:
        return []
    sizes = sorted(len(x) for x in lines)
    ref = sizes[int(0.85 * (len(sizes) - 1))]   # largo "normal" de renglon
    out, cur, prev = [], "", ""
    for line in lines:
        is_heading = bool(HEADING.match(line)) and len(line) < 80
        if cur and (is_heading or (_ends_sentence(prev) and len(prev) < 0.6 * ref)):
            out.append(cur)
            cur = ""
        cur = _join(cur, line)
        prev = line
    if cur:
        out.append(cur)
    return out


_WORD = re.compile(r"^[a-záéíóúñü]{4,}[.,;:)]?$")


def _prose_ratio(text: str) -> float:
    """Que tanto parece prosa: fraccion de palabras normales en minuscula.
    Una pagina de texto da 0.4 o mas; una tabla o figura revuelta da menos de 0.3."""
    tokens = text.split()
    return sum(1 for x in tokens if _WORD.match(x)) / max(1, len(tokens))


def read_pdf(path: Path) -> Parsed:
    parsed = Parsed(name=path.name)
    reader = PdfReader(str(path))
    raw = [(p.extract_text() or "") for p in reader.pages]
    n = len(raw)

    if n == 0 or sum(len(t.strip()) for t in raw) / n < 200:
        parsed.notes.append("Casi no hay texto: parece un PDF escaneado (solo imagenes). Hace falta OCR.")
        return parsed

    pages = [[x.strip() for x in t.splitlines() if x.strip()] for t in raw]

    # 1. Encabezados y pies: lineas cortas que se repiten en muchas paginas
    repeated = set()
    if n >= 4:
        count = Counter()
        for lines in pages:
            for k in {_key(x) for x in lines if len(x) < 120}:
                if k:
                    count[k] += 1
        repeated = {k for k, c in count.items() if c >= max(3, 0.4 * n)}
    removed = 0
    cleaned = []
    for lines in pages:
        keep = []
        for x in lines:
            if PAGE_NUM.match(x) or (len(x) < 120 and _key(x) in repeated):
                removed += 1
            else:
                keep.append(x)
        cleaned.append(keep)
    if removed:
        parsed.notes.append("Se quitaron %d lineas de encabezado, pie o numero de pagina." % removed)

    # 2. Referencias: desde su titulo (en la segunda mitad) hasta el final
    cut_page = None
    for i, lines in enumerate(cleaned):
        if i < n * 0.5:
            continue
        for j, x in enumerate(lines):
            if x.strip().lower() in REF_TITLES:
                cleaned[i] = lines[:j]
                cut_page = i
                break
        if cut_page is not None:
            break
    if cut_page is not None:
        dropped = n - cut_page - 1
        cleaned = cleaned[: cut_page + 1]
        parsed.notes.append(
            "Se descartaron las referencias (desde la pagina %d%s)."
            % (cut_page + 1, ", %d paginas mas" % dropped if dropped else "")
        )

    # 3. Parrafos por pagina, y unir el parrafo que se parte entre dos paginas
    per_page = [_paragraphs(lines) for lines in cleaned]
    for i in range(1, len(per_page)):
        if not per_page[i] or not per_page[i - 1]:
            continue
        last = per_page[i - 1][-1]
        first = per_page[i][0]
        if not _ends_sentence(last) and first[:1].islower():
            per_page[i - 1][-1] = _join(last, first)
            per_page[i] = per_page[i][1:]

    for i, paras in enumerate(per_page, 1):
        text = "\n\n".join(paras).strip()
        if text:
            parsed.pieces.append(Piece("p. %d" % i, text))

    noisy = [p.where[3:] for p in parsed.pieces if _prose_ratio(p.text) < 0.3]
    if noisy:
        parsed.notes.append(
            "Paginas con mucha tabla o figura, que pueden salir revueltas: %s." % ", ".join(noisy)
        )
    return parsed


# ---------------------------------------------------------------- Word

def read_docx(path: Path) -> Parsed:
    parsed = Parsed(name=path.name)
    doc = Document(str(path))
    title, buf = "Inicio", []

    def flush():
        text = "\n\n".join(buf).strip()
        if text:
            parsed.pieces.append(Piece(title, text))
        buf.clear()

    for child in doc.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            par = Paragraph(child, doc)
            text = par.text.strip()
            if not text:
                continue
            style = par.style.name if par.style is not None and par.style.name else ""
            if style.startswith("Heading") or style == "Title":
                flush()
                title = text
            elif style.startswith("List"):
                if buf and buf[-1].startswith("- "):
                    buf[-1] += "\n- " + text     # vinetas seguidas van en renglones juntos
                else:
                    buf.append("- " + text)
            else:
                buf.append(text)
        elif tag == "tbl":
            rows = []
            for row in Table(child, doc).rows:
                cells, last = [], None
                for cell in row.cells:
                    if cell._tc is last:   # celda combinada: python-docx la repite
                        continue
                    last = cell._tc
                    cells.append(cell.text.strip().replace("\n", " "))
                rows.append(" | ".join(cells))
            buf.append("Tabla:\n" + "\n".join(rows))
    flush()

    images = len(doc.inline_shapes)
    if images:
        parsed.notes.append("El documento trae %d imagenes. Su contenido no se lee, solo el texto." % images)
    return parsed


# ---------------------------------------------------------------- entrada

def read_file(path) -> Parsed:
    path = Path(path)
    ext = path.suffix.lower()
    if ext == ".pdf":
        return read_pdf(path)
    if ext == ".docx":
        return read_docx(path)
    if ext in (".txt", ".md"):
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        return Parsed(name=path.name, pieces=[Piece("texto", text)] if text else [])
    raise ValueError("Formato no soportado: %s (usa PDF, DOCX, TXT o MD)" % ext)


def main(argv):
    if len(argv) < 2:
        print("Uso: python -m app.ingest archivo.pdf|archivo.docx")
        return 1
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parsed = read_file(argv[1])
    print("Archivo:", parsed.name)
    print("Pedazos de origen:", len(parsed.pieces), "| caracteres:", parsed.chars,
          "| tokens aprox:", parsed.chars // 4)
    for note in parsed.notes:
        print("Aviso:", note)
    if parsed.pieces:
        for piece in (parsed.pieces[0], parsed.pieces[len(parsed.pieces) // 2]):
            print("\n--- %s ---" % piece.where)
            print(piece.text[:900])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
