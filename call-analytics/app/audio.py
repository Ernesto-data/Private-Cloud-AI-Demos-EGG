"""Preparar el audio para el ASR.

Riva quiere audio de 16 kHz, mono, 16 bits. Lo que subas puede venir en
cualquier formato (mp3, m4a, wav, estéreo...), así que primero lo convertimos
con ffmpeg y luego lo partimos en pedazos, porque gRPC acepta máximo 4 MB por
mensaje. Un minuto de audio ya convertido pesa unos 1.9 MB.
"""

import io
import subprocess
import tempfile
import wave
from pathlib import Path

HZ = 16000
BYTES_POR_MUESTRA = 2  # 16 bits
BYTES_POR_SEGUNDO = HZ * BYTES_POR_MUESTRA

# Cada pedazo mide cerca de OBJETIVO_S. El corte se hace en el momento más callado
# dentro de una zona de +/- un cuarto de ese valor (mínimo 2 s), para no partir
# una palabra por la mitad. Con 10 s: cortes entre los 8 y los 12 s.
#
# Por qué 10 y no 50: con pedazos de 50 s el STT se comió unos 10 s de texto en
# medio; con pedazos de 10 s la transcripción salió completa. Se cambia con
# ASR_PEDAZO_S en el .env.
OBJETIVO_S = 10
VENTANA_S = 0.1  # el silencio se busca en ventanas de 100 ms


class AudioError(Exception):
    """El archivo no se pudo convertir (formato raro, dañado o sin audio)."""


def convertir_a_pcm16k(data: bytes, nombre: str) -> bytes:
    """Cualquier audio -> PCM crudo de 16 kHz, mono, 16 bits (sin encabezado).

    Si el audio es estéreo se mezcla a mono. Usamos un archivo temporal y no un
    pipe porque algunos formatos (m4a, mp4) necesitan poder "saltar" dentro del archivo.
    """
    sufijo = Path(nombre).suffix[:8] or ".audio"
    with tempfile.TemporaryDirectory() as carpeta:
        origen = Path(carpeta) / f"entrada{sufijo}"
        origen.write_bytes(data)
        try:
            r = subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin", "-i", str(origen),
                 "-vn", "-ac", "1", "-ar", str(HZ), "-f", "s16le", "pipe:1"],
                capture_output=True,
                timeout=300,
            )
        except FileNotFoundError:
            raise AudioError("ffmpeg no está instalado en la imagen (revisa el Dockerfile)") from None
        except subprocess.TimeoutExpired:
            raise AudioError("ffmpeg tardó más de 5 minutos convirtiendo el audio") from None
    if r.returncode != 0:
        detalle = r.stderr.decode(errors="replace").strip()[-300:]
        raise AudioError(f"ffmpeg no pudo leer el archivo: {detalle}")
    if not r.stdout:
        raise AudioError("el archivo no tiene pista de audio")
    return r.stdout


def duracion_s(pcm: bytes) -> float:
    return len(pcm) / BYTES_POR_SEGUNDO


def partir(pcm: bytes, objetivo_s: int = OBJETIVO_S) -> list[tuple[float, bytes]]:
    """Parte el audio en pedazos de unos objetivo_s segundos, cortando en pausas.

    Devuelve [(segundo en que empieza el pedazo, bytes PCM), ...]. Si juntas los
    pedazos en orden, obtienes exactamente el audio original. Ningún pedazo pasa
    de objetivo_s + un cuarto (mínimo 2 s), así que con objetivo_s <= 60 siempre
    caben en 4 MB.
    """
    import numpy as np

    margen_s = max(2, objetivo_s // 4)
    muestras = np.frombuffer(pcm[: len(pcm) // BYTES_POR_MUESTRA * BYTES_POR_MUESTRA], dtype="<i2")
    total = len(muestras)
    maximo = (objetivo_s + margen_s) * HZ
    ventana = int(VENTANA_S * HZ)

    cortes = [0]
    inicio = 0
    while total - inicio > maximo:
        a = inicio + (objetivo_s - margen_s) * HZ
        b = inicio + (objetivo_s + margen_s) * HZ
        tramo = muestras[a:b].astype(np.float32)
        n = len(tramo) // ventana
        energia = (tramo[: n * ventana].reshape(n, ventana) ** 2).mean(axis=1)
        # Promedio de 3 ventanas (300 ms): preferimos una pausa larga a un golpe de silencio.
        suave = np.convolve(energia, np.ones(3) / 3, mode="valid")
        j = int(np.argmin(suave))
        corte = a + (j + 1) * ventana + ventana // 2
        cortes.append(corte)
        inicio = corte
    cortes.append(total)

    return [
        (cortes[i] / HZ, pcm[cortes[i] * BYTES_POR_MUESTRA : cortes[i + 1] * BYTES_POR_MUESTRA])
        for i in range(len(cortes) - 1)
    ]


def a_wav(pcm: bytes) -> bytes:
    """Le pone encabezado WAV al PCM crudo (así lo recibe Riva en nuestras pruebas)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(BYTES_POR_MUESTRA)
        w.setframerate(HZ)
        w.writeframes(pcm)
    return buf.getvalue()
