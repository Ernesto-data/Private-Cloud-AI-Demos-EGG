"""Configuración de la app. Todo viene de variables de entorno.

La app no sabe si Postgres o S3 son "los incluidos" o externos: solo lee
DATABASE_URL y S3_ENDPOINT. Lo que cambia entre local y PCAI son valores,
no código.
"""

import os
import ssl
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import certifi


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass(frozen=True)
class Settings:
    database_url: str
    s3_endpoint: str
    s3_access_key: str
    s3_secret_key: str
    s3_bucket: str
    s3_region: str
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_extra_body: str
    asr_base_url: str
    asr_api_key: str
    asr_grpc_target: str
    asr_grpc_tls: bool
    asr_language: str
    asr_pedazo_s: int
    ca_bundle: str


def _env_int(name: str, default: int, minimo: int, maximo: int) -> int:
    try:
        valor = int(os.environ.get(name, "").strip())
    except ValueError:
        return default
    return max(minimo, min(maximo, valor))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "y", "si", "sí", "on")


def load_settings() -> Settings:
    return Settings(
        database_url=_env("DATABASE_URL"),
        s3_endpoint=_env("S3_ENDPOINT"),
        s3_access_key=_env("S3_ACCESS_KEY"),
        s3_secret_key=_env("S3_SECRET_KEY"),
        s3_bucket=_env("S3_BUCKET", "calls"),
        s3_region=_env("S3_REGION", "us-east-1"),
        llm_base_url=_env("LLM_BASE_URL"),
        llm_api_key=_env("LLM_API_KEY"),
        llm_model=_env("LLM_MODEL"),
        llm_extra_body=_env("LLM_EXTRA_BODY"),
        asr_base_url=_env("ASR_BASE_URL"),
        asr_api_key=_env("ASR_API_KEY"),
        asr_grpc_target=_env("ASR_GRPC_TARGET"),
        asr_grpc_tls=_env_bool("ASR_GRPC_TLS", True),
        asr_language=_env("ASR_LANGUAGE", "es-US"),
        asr_pedazo_s=_env_int("ASR_PEDAZO_S", 10, 5, 60),
        ca_bundle=_env("CA_BUNDLE"),
    )


def ca_bundle_path(s: Settings) -> str | None:
    """Ruta a un bundle con las CAs públicas más tu CA interna, o None si no hay CA_BUNDLE.

    Python no usa el almacén de certificados del sistema operativo de tu
    laptop, así que una CA interna hay que dársela explícitamente. Combinamos
    la tuya con las públicas (certifi) para no romper nada más.
    """
    if not s.ca_bundle:
        return None
    extra = Path(s.ca_bundle)
    if not extra.is_file():
        raise FileNotFoundError(
            f"CA_BUNDLE apunta a {s.ca_bundle}, pero ese archivo no existe dentro del contenedor"
        )
    out = Path(tempfile.gettempdir()) / "ca-combined.pem"
    public = Path(certifi.where()).read_text(encoding="utf-8")
    out.write_text(public + "\n" + extra.read_text(encoding="utf-8"), encoding="utf-8")
    return str(out)


def ssl_context(ca_path: str | None) -> ssl.SSLContext:
    return ssl.create_default_context(cafile=ca_path or certifi.where())


def redact_url(url: str) -> str:
    """Oculta la contraseña de una URL para mostrarla en pantalla."""
    if not url:
        return "(vacía)"
    p = urlparse(url)
    if p.password:
        netloc = p.netloc.replace(f":{p.password}@", ":****@")
        return p._replace(netloc=netloc).geturl()
    return url
