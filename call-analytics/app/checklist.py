"""Evaluar una llamada contra un checklist con el LLM.

El LLM decide si cada ítem se cumple y copia la frase que lo prueba. Nosotros
no le creemos a ciegas: comprobamos que esa frase exista de verdad en la
transcripción y de ahí sacamos el minuto, en vez de pedirle al modelo el tiempo.
"""

import bisect
import unicodedata

from config import Settings
from llm import chat_json

RESULTADOS = ("cumple", "no_cumple", "no_aplica")

SISTEMA = """Eres un auditor de calidad de llamadas. Recibes la transcripción de una llamada y una lista de ítems de verificación. Para cada ítem decides:
- "cumple": la llamada lo muestra con claridad.
- "no_cumple": el ítem aplicaba y no se cumplió.
- "no_aplica": no se puede juzgar con esta transcripción (la situación no se dio en la llamada, o depende de quién habla y la transcripción no lo distingue).

Reglas:
1. Básate solo en lo que dice la transcripción. No inventes nada.
2. En "evidencia" copia, tal cual aparece en la transcripción y sin las marcas de tiempo, la frase corta (máximo 25 palabras) que sustenta tu decisión. Si no hay una frase que la sustente, déjala vacía.
3. La transcripción viene de un audio mono: no indica quién dice cada frase.
4. En "nota" puedes escribir una aclaración breve, o dejarla vacía.
5. Responde SOLO con un objeto JSON, sin texto antes ni después, con esta forma:
{"resultados": [{"n": 1, "resultado": "cumple", "evidencia": "frase textual", "nota": ""}]}
Debe haber un elemento por cada ítem, en el mismo orden, con su número "n"."""

_SINONIMOS = {
    "cumple": "cumple", "si": "cumple", "cumplido": "cumple",
    "no_cumple": "no_cumple", "no": "no_cumple", "incumple": "no_cumple", "no_cumplido": "no_cumple",
    "no_aplica": "no_aplica", "na": "no_aplica", "n/a": "no_aplica", "no_determinable": "no_aplica",
}


class ChecklistError(Exception):
    """No se pudo evaluar el checklist. El mensaje se muestra en pantalla."""


def _mmss(segundos: float) -> str:
    m, s = divmod(int(segundos), 60)
    return f"{m:02d}:{s:02d}"


def _norm(texto: str) -> str:
    """Minúsculas, sin acentos ni signos y con espacios simples, para comparar frases."""
    t = unicodedata.normalize("NFKD", texto.lower())
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    return " ".join("".join(ch if ch.isalnum() else " " for ch in t).split())


def _localizar(evidencia: str, segmentos: list[dict]) -> tuple[bool, float | None]:
    """(¿la frase está en la transcripción?, segundo en que empieza el segmento donde aparece)."""
    buscada = _norm(evidencia)
    if not buscada:
        return False, None
    textos, inicios = [], []
    for seg in segmentos:
        t = _norm(seg["texto"])
        if t:
            textos.append(t)
            inicios.append(seg["inicio"])
    todo = " ".join(textos)
    pos = todo.find(buscada)
    if pos < 0:
        return False, None
    arranques, acumulado = [], 0
    for t in textos:
        arranques.append(acumulado)
        acumulado += len(t) + 1
    return True, inicios[bisect.bisect_right(arranques, pos) - 1]


# Nombres públicos: los usa analisis.py.
localizar = _localizar
norm = _norm
mmss = _mmss


def _resultado(valor) -> str:
    clave = _norm(str(valor)).replace(" ", "_")
    return _SINONIMOS.get(clave, "no_aplica")


def _validar(datos, items: list[str], segmentos: list[dict]) -> list[dict]:
    lista = datos.get("resultados") or datos.get("items") if isinstance(datos, dict) else datos
    if not isinstance(lista, list):
        raise ChecklistError("El LLM no devolvió la lista de resultados esperada.")
    por_n = {}
    for pos, r in enumerate(lista, start=1):
        if not isinstance(r, dict):
            continue
        n = r.get("n", pos)
        try:
            por_n[int(n)] = r
        except (TypeError, ValueError):
            por_n[pos] = r

    salida = []
    for n, item in enumerate(items, start=1):
        r = por_n.get(n)
        if r is None:
            salida.append({"item": item, "resultado": "no_aplica", "evidencia": "", "momento_s": None,
                           "verificada": None, "nota": "El modelo no evaluó este ítem."})
            continue
        evidencia = str(r.get("evidencia") or "").strip()
        verificada, momento = (None, None)
        if evidencia:
            verificada, momento = _localizar(evidencia, segmentos)
        salida.append({
            "item": item,
            "resultado": _resultado(r.get("resultado")),
            "evidencia": evidencia,
            "momento_s": momento,
            "verificada": verificada,
            "nota": str(r.get("nota") or "").strip(),
        })
    return salida


def transcripcion_con_tiempos(segmentos: list[dict]) -> str:
    return "\n".join(f"[{_mmss(seg['inicio'])}] {seg['texto']}" for seg in segmentos)


def evaluar_checklist(s: Settings, segmentos: list[dict], items: list[str]) -> list[dict]:
    items = [i.strip() for i in items if i.strip()]
    if not items:
        raise ChecklistError("La plantilla no tiene ítems.")
    if not segmentos:
        raise ChecklistError("La llamada no tiene transcripción.")
    lista = "\n".join(f"{n}. {item}" for n, item in enumerate(items, start=1))
    usuario = f"Transcripción:\n{transcripcion_con_tiempos(segmentos)}\n\nÍtems a verificar:\n{lista}"
    datos = chat_json(s, SISTEMA, usuario)
    return _validar(datos, items, segmentos)
