"""Matematica de vectores. Por ahora solo el coseno, luego lo hacemos con numpy."""
import math


def cosine(a: list[float], b: list[float]) -> float:
    """Similitud coseno: 1 = misma direccion (mismo significado), 0 = sin relacion."""
    if len(a) != len(b):
        raise ValueError("Los vectores deben tener la misma dimension")
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        raise ValueError("Vector nulo")
    return dot / (norm_a * norm_b)
