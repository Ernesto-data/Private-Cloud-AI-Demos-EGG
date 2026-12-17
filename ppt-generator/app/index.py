"""Paso 3c: embeddings de los chunks y busqueda por significado, en memoria.

Flujo:
  1. build(): manda cada chunk a BGE-M3 (por tandas) y guarda los vectores en
     una matriz de numpy, ya normalizados (largo 1).
  2. search(): embebe la pregunta y calcula la similitud contra todos los chunks
     con una sola multiplicacion de matrices. Regresa los k mas parecidos.

Como los vectores estan normalizados, el producto punto ES el coseno.
No hay base vectorial: son unos cientos de chunks y viven mientras corre la app.

Uso suelto (necesita las variables de entorno de los modelos, como la app):
    python -m app.index archivo.pdf "pregunta uno" "pregunta dos"
"""
import sys
import time
from dataclasses import dataclass
from typing import Callable

import numpy as np

from app.chunk import Chunk, chunk_parsed
from app.ingest import read_file

BATCH = 16  # chunks por llamada al endpoint de embeddings

EmbedFn = Callable[[list[str]], list[list[float]]]


@dataclass
class Hit:
    chunk: Chunk
    score: float


def embed_text(chunk: Chunk) -> str:
    """Texto que se manda al modelo. En un Word se antepone el titulo de la seccion
    (da contexto a secciones cortas). En un PDF el 'p. 7' no aporta, no se manda."""
    if chunk.where.startswith("p. "):
        return chunk.text
    return chunk.where + "\n" + chunk.text


def _normalize(m: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(m, axis=-1, keepdims=True)
    return m / np.maximum(norms, 1e-12)


class VectorIndex:
    def __init__(self, chunks: list[Chunk], vectors: np.ndarray, embed: EmbedFn):
        self.chunks = chunks
        self.vectors = vectors      # (n_chunks, dim), normalizada
        self._embed = embed
        self.seconds = 0.0          # lo que tardo build()

    @classmethod
    def build(cls, chunks: list[Chunk], embed: EmbedFn, batch: int = BATCH) -> "VectorIndex":
        if not chunks:
            raise ValueError("No hay chunks que indexar")
        t0 = time.perf_counter()
        rows: list[list[float]] = []
        for i in range(0, len(chunks), batch):
            rows.extend(embed([embed_text(c) for c in chunks[i:i + batch]]))
        if len(rows) != len(chunks):
            raise RuntimeError("El modelo regreso %d vectores para %d chunks" % (len(rows), len(chunks)))
        index = cls(chunks, _normalize(np.asarray(rows, dtype=np.float32)), embed)
        index.seconds = time.perf_counter() - t0
        return index

    def search(self, query: str, k: int = 5) -> list[Hit]:
        q = _normalize(np.asarray(self._embed([query])[0], dtype=np.float32))
        scores = self.vectors @ q
        k = min(k, len(self.chunks))
        top = np.argsort(-scores)[:k]
        return [Hit(self.chunks[i], float(scores[i])) for i in top]


# ---------------------------------------------------------------- prueba suelta

def _clients():
    # Import aqui adentro para que este modulo se pueda importar sin openai (pruebas)
    from app.config import Settings
    from app.llm import ModelClients

    settings = Settings.from_env()
    if settings.missing:
        raise SystemExit("Faltan variables de entorno: " + ", ".join(settings.missing))
    return ModelClients(settings)


def main(argv):
    if len(argv) < 3:
        print('Uso: python -m app.index archivo.pdf "pregunta" ["otra pregunta" ...]')
        return 1
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parsed = read_file(argv[1])
    chunks = chunk_parsed(parsed)
    print("Archivo:", parsed.name, "| chunks:", len(chunks))

    clients = _clients()
    try:
        index = VectorIndex.build(chunks, clients.embed)
    except Exception as exc:  # error de red, certificado, token...
        print("\nFallo al calcular embeddings:", type(exc).__name__, str(exc)[:300])
        return 2
    print("Embeddings listos: %d vectores de %d dimensiones en %.1f s"
          % (index.vectors.shape[0], index.vectors.shape[1], index.seconds))

    for question in argv[2:]:
        t0 = time.perf_counter()
        hits = index.search(question, k=5)
        print("\n=== Pregunta: %s  (%.2f s) ===" % (question, time.perf_counter() - t0))
        for rank, h in enumerate(hits, 1):
            snippet = " ".join(h.chunk.text.split())[:220]
            print("%d) %.3f  %s  (chunk %d)\n   %s..." % (rank, h.score, h.chunk.where, h.chunk.id, snippet))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
