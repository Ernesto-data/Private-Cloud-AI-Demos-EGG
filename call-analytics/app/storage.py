"""Audios en S3: subir, listar y bajar.

Todo pasa por s3_client(). Si mañana el S3 es otro (el de un PCAI, AWS...),
cambian los valores del .env y este archivo queda igual.
"""

import re
from datetime import datetime, timezone

from config import Settings, ca_bundle_path

PREFIJO = "audios/"

# Extensiones que aceptamos y el tipo MIME para reproducirlas en pantalla.
FORMATOS = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
    "flac": "audio/flac",
    "ogg": "audio/ogg",
}


def s3_client(s: Settings):
    import boto3
    from botocore.config import Config

    ca = ca_bundle_path(s)
    return boto3.client(
        "s3",
        endpoint_url=s.s3_endpoint,
        aws_access_key_id=s.s3_access_key,
        aws_secret_access_key=s.s3_secret_key,
        region_name=s.s3_region,
        verify=ca if ca else True,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=5,
            read_timeout=30,
            retries={"max_attempts": 2},
        ),
    )


def nombre_seguro(filename: str) -> str:
    """Deja solo letras, números, punto, guion y guion bajo."""
    limpio = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("._") or "audio"
    return limpio


def clave_nueva(filename: str, ahora: datetime | None = None) -> str:
    """audios/20261214-183045-nombre.wav. La fecha evita pisar archivos con el mismo nombre."""
    ahora = ahora or datetime.now(timezone.utc)
    return f"{PREFIJO}{ahora:%Y%m%d-%H%M%S}-{nombre_seguro(filename)}"


def mime_de(key: str) -> str:
    ext = key.rsplit(".", 1)[-1].lower() if "." in key else ""
    return FORMATOS.get(ext, "audio/wav")


def subir_audio(s: Settings, filename: str, data: bytes, content_type: str | None = None) -> str:
    key = clave_nueva(filename)
    s3_client(s).put_object(
        Bucket=s.s3_bucket,
        Key=key,
        Body=data,
        ContentType=content_type or mime_de(key),
    )
    return key


def listar_audios(s: Settings) -> list[dict]:
    """Los audios del bucket, el más reciente primero."""
    client = s3_client(s)
    items = []
    for pagina in client.get_paginator("list_objects_v2").paginate(Bucket=s.s3_bucket, Prefix=PREFIJO):
        for obj in pagina.get("Contents", []):
            items.append(
                {"key": obj["Key"], "bytes": obj["Size"], "fecha": obj["LastModified"]}
            )
    items.sort(key=lambda i: i["fecha"], reverse=True)
    return items


def bajar_audio(s: Settings, key: str) -> bytes:
    return s3_client(s).get_object(Bucket=s.s3_bucket, Key=key)["Body"].read()
