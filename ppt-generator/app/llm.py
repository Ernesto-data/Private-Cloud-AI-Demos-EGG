"""Cliente para hablar con los dos modelos de PCAI.

Los endpoints de PCAI hablan el mismo protocolo que OpenAI, por eso usamos
el SDK de openai: solo le cambiamos la direccion (base_url) y el token (api_key).
No sale nada hacia OpenAI.
"""
import re
import time
from dataclasses import dataclass

import httpx
from openai import OpenAI

from .config import DEFAULT_WINDOW, Settings, chars_for_window


@dataclass
class ChatResult:
    text: str
    seconds: float
    prompt_tokens: int | None
    completion_tokens: int | None


def parse_max_model_len(payload: dict, model: str) -> int | None:
    """Saca max_model_len de la respuesta de GET /v1/models (vLLM lo incluye).
    Busca el modelo por nombre y, si no esta, usa el primero de la lista."""
    items = payload.get("data") or []
    for item in sorted(items, key=lambda it: it.get("id") != model):
        value = item.get("max_model_len")
        if isinstance(value, int) and value > 0:
            return value
    return None


_CTX_MSG = re.compile(r"maximum context length is ([\d,]+)", re.I)


def parse_context_error(message: str) -> int | None:
    """vLLM rechaza un max_tokens imposible diciendo 'maximum context length is N tokens'."""
    m = _CTX_MSG.search(message or "")
    return int(m.group(1).replace(",", "")) if m else None


class ModelClients:
    def __init__(self, settings: Settings):
        self.s = settings
        self._window = None   # (tokens, origen), se calcula una sola vez
        self.window_note = ""  # por que se uso el respaldo (sin datos sensibles)
        # Un solo cliente HTTP compartido: aqui se decide en que certificados confiar
        self._http = http = httpx.Client(
            verify=settings.ca_bundle or True,
            timeout=httpx.Timeout(settings.timeout_s, connect=15.0),
        )
        self._llm = OpenAI(base_url=settings.llm.base_url, api_key=settings.llm.api_key, http_client=http)
        self._emb = OpenAI(base_url=settings.emb.base_url, api_key=settings.emb.api_key, http_client=http)

    def chat(self, messages: list[dict], max_tokens: int = 200, temperature: float = 0.2,
             response_format: dict | None = None) -> ChatResult:
        """response_format: {"type": "json_schema", ...} fuerza una salida que cumpla un esquema JSON."""
        t0 = time.perf_counter()
        extra = {}
        if response_format is not None:
            extra["response_format"] = response_format
        r = self._llm.chat.completions.create(
            model=self.s.llm.model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            # Prende o apaga el razonamiento de Qwen. Se pasa tal cual al servidor.
            extra_body={"chat_template_kwargs": {"enable_thinking": self.s.llm_thinking}},
            **extra,
        )
        seconds = time.perf_counter() - t0
        usage = r.usage
        return ChatResult(
            text=(r.choices[0].message.content or "").strip(),
            seconds=seconds,
            prompt_tokens=usage.prompt_tokens if usage else None,
            completion_tokens=usage.completion_tokens if usage else None,
        )

    def embed(self, texts: list[str]) -> list[list[float]]:
        r = self._emb.embeddings.create(model=self.s.emb.model, input=texts)
        return [d.embedding for d in sorted(r.data, key=lambda d: d.index)]

    def window(self) -> tuple[int, str]:
        """Ventana del LLM en tokens y de donde salio: ("env", "detectada" o "respaldo").
        Si LLM_MAX_MODEL_LEN esta en el .env, manda ese. Si no, se le pregunta al
        endpoint. Si tampoco contesta, se usa DEFAULT_WINDOW."""
        if self._window is None:
            if self.s.max_model_len > 0:
                self._window = (self.s.max_model_len, "env")
            else:
                found = None
                try:
                    r = self._http.get(self.s.llm.base_url + "/models",
                                       headers={"Authorization": "Bearer " + self.s.llm.api_key})
                    r.raise_for_status()
                    payload = r.json()
                    found = parse_max_model_len(payload, self.s.llm.model)
                    if not found:
                        items = payload.get("data") or [] if isinstance(payload, dict) else []
                        keys = sorted(items[0].keys()) if items and isinstance(items[0], dict) else []
                        self.window_note = ("el endpoint contesto, pero sin max_model_len. Campos que trae: %s"
                                            % (", ".join(keys) or "(ninguno)"))
                except Exception as exc:   # sin red, sin permiso, JSON raro: se usa el respaldo
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    self.window_note = "%s%s" % (type(exc).__name__, " (HTTP %d)" % status if status else "")
                    found = None
                if found:
                    self._window = (found, "detectada")
                else:
                    probed = self._probe_window()
                    self._window = (probed, "sondeada") if probed else (DEFAULT_WINDOW, "respaldo")
        return self._window

    def _probe_window(self) -> int | None:
        """Pide 10 millones de tokens de salida con un prompt de 1 palabra. vLLM lo rechaza
        ANTES de generar y en el error dice la ventana. No cuesta nada de GPU."""
        try:
            self._llm.chat.completions.create(
                model=self.s.llm.model,
                messages=[{"role": "user", "content": "hola"}],
                max_tokens=10_000_000,
                extra_body={"chat_template_kwargs": {"enable_thinking": False}},
            )
        except Exception as exc:
            found = parse_context_error(str(exc)) or parse_context_error(str(getattr(exc, "message", "")))
            if found:
                return found
            self.window_note += " | sonda: " + type(exc).__name__
        return None

    def context_chars(self) -> int:
        return chars_for_window(self.window()[0])
