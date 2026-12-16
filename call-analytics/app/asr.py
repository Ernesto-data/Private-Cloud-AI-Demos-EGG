"""Transcripción por gRPC con el STT (Riva), en modo offline.

Se manda cada pedazo de audio con una llamada Recognize. No usamos la clase Auth
del cliente de Riva: con TLS manda el header "authorization" dos veces y el
gateway rechaza el token. Aquí armamos nosotros el canal y mandamos el token una
sola vez. Del paquete de Riva solo tomamos los mensajes (protos).
"""

import time
from pathlib import Path
from urllib.parse import urlparse

from audio import BYTES_POR_SEGUNDO, HZ, a_wav
from config import Settings, ca_bundle_path


class AsrError(Exception):
    """Algo falló al transcribir. El mensaje está pensado para mostrarse en pantalla."""


def _protos():
    from riva.client.proto import riva_asr_pb2 as rasr
    from riva.client.proto import riva_asr_pb2_grpc as rasr_grpc

    return rasr, rasr_grpc


def _destino(raw: str) -> str:
    raw = raw.strip()
    if "://" in raw:
        raw = urlparse(raw).netloc
    return raw.rstrip("/")


def _abrir_canal(s: Settings):
    import grpc

    destino = _destino(s.asr_grpc_target)
    if not s.asr_grpc_tls:
        return grpc.insecure_channel(destino)
    ca = ca_bundle_path(s)
    pem = Path(ca).read_bytes() if ca else None
    return grpc.secure_channel(destino, grpc.ssl_channel_credentials(root_certificates=pem))


def _reconocer(stub, s: Settings, wav: bytes):
    import grpc

    rasr, _ = _protos()
    config = rasr.RecognitionConfig(
        language_code=s.asr_language,
        max_alternatives=1,
        enable_automatic_punctuation=True,
        enable_word_time_offsets=True,
        sample_rate_hertz=HZ,
        audio_channel_count=1,
    )
    pedido = rasr.RecognizeRequest(config=config, audio=wav)
    metadata = [("authorization", f"Bearer {s.asr_api_key}")] if s.asr_api_key else None

    for intento in range(3):
        try:
            return stub.Recognize(pedido, timeout=180, metadata=metadata)
        except grpc.RpcError as e:
            codigo = e.code()
            transitorio = codigo in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED)
            if transitorio and intento < 2:
                time.sleep(1 + intento)
                continue
            if codigo in (grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.UNAUTHENTICATED):
                raise AsrError("El STT rechazó el token (¿JWT vencido?). Pega uno nuevo en ASR_API_KEY.") from e
            raise AsrError(f"El STT respondió {codigo.name}: {str(e.details() or '')[:200]}") from e


def _segmentos(respuesta, inicio_pedazo_s: float, duracion_pedazo_s: float) -> list[dict]:
    """Convierte la respuesta de Riva en segmentos con tiempos absolutos (desde el inicio de la llamada)."""
    salida = []
    fin_pedazo_s = inicio_pedazo_s + duracion_pedazo_s
    for r in respuesta.results:
        if not r.alternatives:
            continue
        alt = r.alternatives[0]
        texto = alt.transcript.strip()
        # Riva a veces devuelve un resultado que es solo un "." con tiempos fuera del audio.
        # Si no tiene ni una letra o número, no es texto: se descarta.
        if not any(ch.isalnum() for ch in texto):
            continue
        palabras = list(alt.words)
        if palabras:
            ini = inicio_pedazo_s + palabras[0].start_time / 1000
            fin = inicio_pedazo_s + palabras[-1].end_time / 1000
        else:
            ini, fin = inicio_pedazo_s, fin_pedazo_s
        # Los tiempos nunca pueden salir del pedazo que mandamos.
        ini, fin = min(ini, fin_pedazo_s), min(fin, fin_pedazo_s)
        salida.append({"inicio": round(ini, 2), "fin": round(fin, 2), "texto": texto})
    return salida


def transcribir_pedazos(s: Settings, pedazos: list[tuple[float, bytes]], al_avanzar=None) -> list[dict]:
    """Transcribe los pedazos en orden. al_avanzar(hechos, total) sirve para mostrar una barra de progreso."""
    if not s.asr_grpc_target:
        raise AsrError("Falta ASR_GRPC_TARGET en el .env.")
    try:
        _protos()
    except ImportError:
        raise AsrError("Falta el paquete nvidia-riva-client (revisa requirements.txt y reconstruye la imagen).") from None

    _, rasr_grpc = _protos()
    segmentos: list[dict] = []
    with _abrir_canal(s) as canal:
        stub = rasr_grpc.RivaSpeechRecognitionStub(canal)
        for i, (inicio_s, pcm) in enumerate(pedazos, start=1):
            respuesta = _reconocer(stub, s, a_wav(pcm))
            segmentos += _segmentos(respuesta, inicio_s, len(pcm) / BYTES_POR_SEGUNDO)
            if al_avanzar:
                al_avanzar(i, len(pedazos))
    # Riva no siempre devuelve los resultados de un pedazo en orden cronológico.
    segmentos.sort(key=lambda seg: seg["inicio"])
    return segmentos


def texto_completo(segmentos: list[dict]) -> str:
    return " ".join(seg["texto"] for seg in segmentos)
