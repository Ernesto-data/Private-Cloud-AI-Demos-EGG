"""Configuracion de la app, toda por variables de entorno.

Nada de tokens ni URLs en el codigo: el mismo contenedor corre en tu laptop
y en PCAI cambiando solo las variables (en PCAI, con un Secret).
"""
import os
from dataclasses import dataclass


DEFAULT_WINDOW = 32768   # solo si no se pudo detectar ni viene en el .env


def chars_for_window(tokens: int) -> int:
    """Cuanto contexto (en caracteres) se le manda completo al LLM.
    La mitad de la ventana: el resto es para el menu, las instrucciones y la respuesta.
    Se calcula a 3 caracteres por token, que es conservador para espanol."""
    return int(tokens * 0.5 * 3)


@dataclass(frozen=True)
class ModelEndpoint:
    base_url: str
    model: str
    api_key: str


@dataclass(frozen=True)
class Settings:
    llm: ModelEndpoint
    emb: ModelEndpoint
    ca_bundle: str | None   # ruta al certificado raiz de PCAI, si hace falta
    llm_thinking: bool      # Qwen 3.8 trae el razonamiento prendido por defecto
    timeout_s: float        # un modelo apagado tarda en arrancar (cold start)
    max_model_len: int = 0   # ventana del LLM en tokens. 0 = detectarla (GET /v1/models)

    @property
    def context_chars(self) -> int:
        """Lo mismo que chars_for_window, con el valor del .env (o el de respaldo)."""
        return chars_for_window(self.max_model_len or DEFAULT_WINDOW)

    @property
    def missing(self) -> list[str]:
        """Nombres de las variables obligatorias que no estan definidas."""
        required = {
            "LLM_BASE_URL": self.llm.base_url,
            "LLM_MODEL": self.llm.model,
            "LLM_API_KEY": self.llm.api_key,
            "EMB_BASE_URL": self.emb.base_url,
            "EMB_MODEL": self.emb.model,
            "EMB_API_KEY": self.emb.api_key,
        }
        return [name for name, value in required.items() if not value]

    @classmethod
    def from_env(cls, env=os.environ) -> "Settings":
        def get(name: str, default: str = "") -> str:
            return env.get(name, default).strip()

        return cls(
            llm=ModelEndpoint(
                base_url=get("LLM_BASE_URL").rstrip("/"),
                model=get("LLM_MODEL"),
                api_key=get("LLM_API_KEY"),
            ),
            emb=ModelEndpoint(
                base_url=get("EMB_BASE_URL").rstrip("/"),
                model=get("EMB_MODEL"),
                api_key=get("EMB_API_KEY"),
            ),
            ca_bundle=get("CA_BUNDLE") or None,
            llm_thinking=get("LLM_THINKING", "false").lower() in ("1", "true", "yes", "si"),
            timeout_s=float(get("TIMEOUT_S", "120")),
            max_model_len=int(get("LLM_MAX_MODEL_LEN", "0") or 0),
        )
