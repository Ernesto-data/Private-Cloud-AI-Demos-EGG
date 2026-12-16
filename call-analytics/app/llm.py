"""Cliente mínimo para el LLM (cualquier endpoint compatible con OpenAI).

Pedimos las respuestas en JSON y lo extraemos con cuidado, porque según el
modelo puede venir envuelto en ```json, precedido de un bloque <think> o con
texto alrededor.
"""

import json
import re
import urllib.error
import urllib.request

from config import Settings, ca_bundle_path, ssl_context


class LlmError(Exception):
    """El LLM no contestó bien. El mensaje está pensado para mostrarse en pantalla."""


def _extra(s: Settings) -> dict:
    if not s.llm_extra_body:
        return {}
    try:
        extra = json.loads(s.llm_extra_body)
    except json.JSONDecodeError as e:
        raise LlmError(f"LLM_EXTRA_BODY no es un JSON válido: {e}") from None
    if not isinstance(extra, dict):
        raise LlmError("LLM_EXTRA_BODY debe ser un objeto JSON, por ejemplo {\"chat_template_kwargs\": {...}}")
    return extra


def _chat(s: Settings, mensajes: list[dict], max_tokens: int) -> str:
    if not s.llm_base_url or not s.llm_model:
        raise LlmError("Faltan LLM_BASE_URL o LLM_MODEL en el .env.")
    cuerpo = {"model": s.llm_model, "messages": mensajes, "temperature": 0, "max_tokens": max_tokens}
    cuerpo.update(_extra(s))
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if s.llm_api_key:
        headers["Authorization"] = f"Bearer {s.llm_api_key}"
    pedido = urllib.request.Request(
        s.llm_base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(cuerpo).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(pedido, timeout=180, context=ssl_context(ca_bundle_path(s))) as r:
            datos = json.loads(r.read())
    except urllib.error.HTTPError as e:
        detalle = e.read().decode("utf-8", errors="replace")[:300]
        raise LlmError(f"El LLM respondió HTTP {e.code}: {detalle}") from None
    except Exception as e:
        raise LlmError(f"No se pudo hablar con el LLM: {type(e).__name__}: {e}") from None

    try:
        eleccion = datos["choices"][0]
        contenido = eleccion["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError):
        raise LlmError(f"Respuesta inesperada del LLM: {str(datos)[:300]}") from None
    if not contenido.strip() and eleccion.get("finish_reason") == "length":
        raise LlmError(
            "El LLM se quedó sin tokens antes de contestar (¿está 'pensando' demasiado?). "
            "Prueba desactivar el razonamiento con LLM_EXTRA_BODY en el .env."
        )
    return contenido


def extraer_json(texto: str):
    """Saca el primer objeto JSON de la respuesta del modelo. Lanza ValueError si no hay."""
    texto = re.sub(r"<think>.*?</think>", "", texto, flags=re.DOTALL)
    if "</think>" in texto:  # algunos modelos omiten la etiqueta de apertura
        texto = texto.rsplit("</think>", 1)[1]
    texto = re.sub(r"```(?:json)?", "", texto)
    # Primero el caso limpio: toda la respuesta es JSON (objeto o lista).
    try:
        return json.loads(texto.strip())
    except json.JSONDecodeError:
        pass
    # Si no, tomamos desde la primera llave/corchete hasta el último de su tipo.
    inicios = [i for i in (texto.find("{"), texto.find("[")) if i >= 0]
    if not inicios:
        raise ValueError("no hay JSON en la respuesta")
    ini = min(inicios)
    cierre = "}" if texto[ini] == "{" else "]"
    fin = texto.rfind(cierre)
    if fin <= ini:
        raise ValueError("no hay JSON en la respuesta")
    return json.loads(texto[ini : fin + 1])


def chat_json(s: Settings, sistema: str, usuario: str, max_tokens: int = 4096) -> dict:
    """Manda la pregunta y devuelve el JSON de la respuesta. Reintenta una vez si no viene JSON válido."""
    mensajes = [{"role": "system", "content": sistema}, {"role": "user", "content": usuario}]
    ultima = ""
    for _ in range(2):
        ultima = _chat(s, mensajes, max_tokens)
        try:
            return extraer_json(ultima)
        except ValueError:
            mensajes += [
                {"role": "assistant", "content": ultima},
                {"role": "user", "content": "Tu respuesta no era un JSON válido. Responde únicamente con el objeto JSON, sin texto antes ni después."},
            ]
    raise LlmError(f"El LLM no devolvió un JSON válido. Respuesta: {ultima[:300]}")
