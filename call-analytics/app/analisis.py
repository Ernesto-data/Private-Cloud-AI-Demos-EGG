"""Sentimiento y resumen de una llamada con el LLM.

Mismo criterio que el checklist: el modelo propone y la app verifica. La frase
que el modelo da como respaldo del sentimiento se busca en la transcripción, y
el minuto lo calculamos nosotros.
"""

from checklist import localizar, norm, transcripcion_con_tiempos
from config import Settings
from llm import chat_json

SENTIMIENTOS = ("positivo", "neutral", "negativo", "mixto")

SISTEMA_SENTIMIENTO = """Eres un analista de llamadas. Recibes la transcripción de una grabación y evalúas el sentimiento de la conversación completa.

Reglas:
1. Básate solo en lo que dice la transcripción. No inventes nada.
2. El audio es mono: no se sabe quién dice cada frase. Evalúa el tono general de la conversación, no de una persona en particular.
3. Cada valoración es una de: "positivo", "neutral", "negativo" o "mixto" (mezcla clara de positivo y negativo).
4. "general" es la valoración de toda la grabación. "inicio" es la del primer tercio y "final" la del último tercio.
5. "evidencia" es una frase corta (máximo 25 palabras) copiada tal cual de la transcripción, sin marcas de tiempo, que respalde "general". Si no hay una frase que lo respalde, déjala vacía.
6. "explicacion" es una sola oración que justifica "general".
7. Responde SOLO con un objeto JSON, sin texto antes ni después:
{"general": "neutral", "inicio": "neutral", "final": "positivo", "evidencia": "frase textual", "explicacion": "una oración"}"""

SISTEMA_RESUMEN = """Eres un analista de llamadas. Recibes la transcripción de una grabación y escribes un resumen para alguien que no la escuchó.

Reglas:
1. Básate solo en lo que dice la transcripción. No inventes nada.
2. "motivo": de qué trata la grabación o por qué se llamó, en una oración.
3. "resumen": entre 2 y 4 oraciones con lo más importante.
4. "resolucion": cómo terminó (qué se resolvió, acordó o concluyó), en una oración. Si no se resolvió nada, dilo.
5. "pendientes": lista de cosas que quedaron por hacer. Lista vacía si no hay.
6. Escribe en español, claro y directo.
7. Responde SOLO con un objeto JSON, sin texto antes ni después:
{"motivo": "...", "resumen": "...", "resolucion": "...", "pendientes": ["..."]}"""


class AnalisisError(Exception):
    """No se pudo analizar. El mensaje se muestra en pantalla."""


def _sentimiento(valor) -> str:
    """Normaliza lo que diga el modelo a uno de los valores conocidos."""
    v = norm(str(valor or ""))
    return v if v in SENTIMIENTOS else "indeterminado"


def _texto(valor) -> str:
    return str(valor or "").strip()


def _transcripcion(segmentos: list[dict]) -> str:
    if not segmentos:
        raise AnalisisError("La llamada no tiene transcripción.")
    return "Transcripción:\n" + transcripcion_con_tiempos(segmentos)


def analizar_sentimiento(s: Settings, segmentos: list[dict]) -> dict:
    datos = chat_json(s, SISTEMA_SENTIMIENTO, _transcripcion(segmentos))
    if not isinstance(datos, dict):
        raise AnalisisError("El LLM no devolvió el sentimiento en el formato esperado.")
    evidencia = _texto(datos.get("evidencia"))
    verificada, momento = (None, None)
    if evidencia:
        verificada, momento = localizar(evidencia, segmentos)
    return {
        "general": _sentimiento(datos.get("general")),
        "inicio": _sentimiento(datos.get("inicio")),
        "final": _sentimiento(datos.get("final")),
        "evidencia": evidencia,
        "momento_s": momento,
        "verificada": verificada,
        "explicacion": _texto(datos.get("explicacion")),
    }


def resumir(s: Settings, segmentos: list[dict]) -> dict:
    datos = chat_json(s, SISTEMA_RESUMEN, _transcripcion(segmentos))
    if not isinstance(datos, dict):
        raise AnalisisError("El LLM no devolvió el resumen en el formato esperado.")
    pendientes = datos.get("pendientes") or []
    if isinstance(pendientes, str):
        pendientes = [pendientes]
    if not isinstance(pendientes, list):
        pendientes = []
    resumen = {
        "motivo": _texto(datos.get("motivo")),
        "resumen": _texto(datos.get("resumen")),
        "resolucion": _texto(datos.get("resolucion")),
        "pendientes": [p for p in (_texto(x) for x in pendientes) if p],
    }
    if not resumen["resumen"]:
        raise AnalisisError("El LLM no escribió el resumen. Intenta de nuevo.")
    return resumen
