"""Pruebas de conexión a cada servicio. Cada una devuelve un Check, nunca lanza error."""

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from config import Settings, ca_bundle_path, ssl_context


@dataclass
class Check:
    name: str
    status: str  # "ok" | "fail" | "skip"
    detail: str


def _host(url: str) -> str:
    return urlparse(url).hostname or url


def check_tls(s: Settings) -> Check:
    if not s.ca_bundle:
        return Check("CA interna", "skip", "CA_BUNDLE vacío, se usan solo las CAs públicas")
    try:
        ca_bundle_path(s)
        return Check("CA interna", "ok", f"Bundle combinado listo ({s.ca_bundle})")
    except Exception as e:
        return Check("CA interna", "fail", f"{type(e).__name__}: {e}")


def check_postgres(s: Settings) -> Check:
    if not s.database_url:
        return Check("Postgres", "skip", "DATABASE_URL vacío")
    try:
        import psycopg

        with psycopg.connect(s.database_url, connect_timeout=5) as conn:
            version = conn.execute("select version()").fetchone()[0]
        return Check("Postgres", "ok", f"{_host(s.database_url)}: {version.split(',')[0]}")
    except Exception as e:
        return Check("Postgres", "fail", f"{_host(s.database_url)}: {type(e).__name__}: {e}")


def check_s3(s: Settings) -> Check:
    if not s.s3_endpoint:
        return Check("S3", "skip", "S3_ENDPOINT vacío")
    try:
        import boto3
        from botocore.config import Config
        from botocore.exceptions import ClientError

        ca = ca_bundle_path(s)
        client = boto3.client(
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
                read_timeout=10,
                retries={"max_attempts": 1},
            ),
        )
        created = False
        try:
            client.head_bucket(Bucket=s.s3_bucket)
        except ClientError as e:
            code = str(e.response.get("Error", {}).get("Code", ""))
            if code not in ("404", "NoSuchBucket", "NotFound"):
                raise
            kwargs = {"Bucket": s.s3_bucket}
            if s.s3_region != "us-east-1":
                kwargs["CreateBucketConfiguration"] = {"LocationConstraint": s.s3_region}
            client.create_bucket(**kwargs)
            created = True
        note = "bucket creado" if created else "bucket existe"
        return Check("S3", "ok", f"{_host(s.s3_endpoint)}: {note} ({s.s3_bucket})")
    except Exception as e:
        return Check("S3", "fail", f"{_host(s.s3_endpoint)}: {type(e).__name__}: {e}")


def _http_get(url: str, api_key: str, ca: str | None, timeout: int = 8) -> tuple[int, bytes]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout, context=ssl_context(ca)) as r:
        return r.status, r.read()


def check_llm(s: Settings) -> Check:
    if not s.llm_base_url:
        return Check("LLM", "skip", "LLM_BASE_URL vacío")
    try:
        ca = ca_bundle_path(s)
        _, body = _http_get(s.llm_base_url.rstrip("/") + "/models", s.llm_api_key, ca)
        ids = [m.get("id", "") for m in json.loads(body).get("data", [])]
        if not s.llm_model:
            return Check("LLM", "ok", f"{len(ids)} modelos disponibles, pero falta definir LLM_MODEL")
        if s.llm_model not in ids:
            muestra = ", ".join(ids[:5]) or "ninguno"
            return Check("LLM", "fail", f"Responde, pero '{s.llm_model}' no aparece. Disponibles: {muestra}")
        return Check("LLM", "ok", f"{_host(s.llm_base_url)}: modelo '{s.llm_model}' disponible")
    except urllib.error.HTTPError as e:
        return Check("LLM", "fail", f"{_host(s.llm_base_url)}: HTTP {e.code} {e.reason}")
    except Exception as e:
        return Check("LLM", "fail", f"{_host(s.llm_base_url)}: {type(e).__name__}: {e}")


def check_asr(s: Settings) -> Check:
    if not s.asr_base_url:
        return Check("ASR", "skip", "ASR_BASE_URL vacío")
    base = s.asr_base_url.rstrip("/")
    last_error = ""
    try:
        ca = ca_bundle_path(s)
    except Exception as e:
        return Check("ASR", "fail", f"{type(e).__name__}: {e}")
    # No sabemos cuál ruta de salud expone tu servicio, probamos las comunes.
    for path in ("/v1/health/ready", "/v1/models"):
        try:
            _http_get(base + path, s.asr_api_key, ca)
            return Check("ASR", "ok", f"{_host(base)}: responde en {path}")
        except urllib.error.HTTPError as e:
            last_error = f"{path} -> HTTP {e.code} {e.reason}"
        except Exception as e:
            last_error = f"{path} -> {type(e).__name__}: {e}"
    return Check("ASR", "fail", f"{_host(base)}: {last_error}")


# Método de transcripción offline de Riva. Lo usamos solo para probar el camino:
# se manda un mensaje vacío a propósito. Si el servicio contesta "argumento
# inválido", sabemos que la ruta, el TLS y el token funcionan, sin gastar GPU.
_RIVA_RECOGNIZE = "/nvidia.riva.asr.RivaSpeechRecognition/Recognize"


def _grpc_target(raw: str) -> str:
    """Acepta 'host', 'host:puerto' o por error una URL completa, y deja host[:puerto]."""
    raw = raw.strip()
    if "://" in raw:
        raw = urlparse(raw).netloc
    return raw.rstrip("/")


def check_asr_grpc(s: Settings) -> Check:
    name = "ASR gRPC"
    if not s.asr_grpc_target:
        return Check(name, "skip", "ASR_GRPC_TARGET vacío")
    target = _grpc_target(s.asr_grpc_target)
    tls = "con TLS" if s.asr_grpc_tls else "sin TLS"
    try:
        import grpc
    except ImportError:
        return Check(name, "fail", "Falta el paquete grpcio (revisa requirements.txt)")

    channel = None
    try:
        if s.asr_grpc_tls:
            ca = ca_bundle_path(s)
            pem = Path(ca).read_bytes() if ca else None
            channel = grpc.secure_channel(target, grpc.ssl_channel_credentials(root_certificates=pem))
        else:
            channel = grpc.insecure_channel(target)
        # Un solo header "authorization". No uses el cliente de Riva para esta prueba:
        # con TLS duplica el header y el gateway rechaza el token.
        metadata = [("authorization", f"Bearer {s.asr_api_key}")] if s.asr_api_key else None
        channel.unary_unary(_RIVA_RECOGNIZE)(b"", timeout=8, metadata=metadata)
        return Check(name, "ok", f"{target} ({tls}): responde")
    except grpc.RpcError as e:
        code = e.code()
        detalle = str(e.details() or "")[:160]
        if code == grpc.StatusCode.INVALID_ARGUMENT:
            return Check(name, "ok", f"{target} ({tls}): llegó a Riva y el token es válido")
        if code in (grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.UNAUTHENTICATED):
            return Check(name, "fail", f"{target}: rechazó el token (¿JWT vencido o inválido?). {detalle}")
        if code == grpc.StatusCode.UNAVAILABLE:
            return Check(
                name, "fail",
                f"{target} ({tls}): no se pudo conectar. Revisa el host, ASR_GRPC_TLS y la CA. {detalle}",
            )
        if code == grpc.StatusCode.UNIMPLEMENTED:
            return Check(name, "fail", f"{target}: contestó algo que no es Riva (¿puerto equivocado?). {detalle}")
        if code == grpc.StatusCode.DEADLINE_EXCEEDED:
            return Check(name, "fail", f"{target} ({tls}): no contestó a tiempo")
        return Check(name, "fail", f"{target}: {code.name}. {detalle}")
    except Exception as e:
        return Check(name, "fail", f"{target}: {type(e).__name__}: {e}")
    finally:
        if channel is not None:
            channel.close()


def run_all(s: Settings) -> list[Check]:
    return [
        check_tls(s),
        check_postgres(s),
        check_s3(s),
        check_llm(s),
        check_asr(s),
        check_asr_grpc(s),
    ]
