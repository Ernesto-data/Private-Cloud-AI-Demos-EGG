"""Donde guarda sus cosas la app.

Todo cuelga de una sola carpeta, DATA_DIR:
  templates/   plantillas que sube la persona (su analisis y el .pptx)
  history/     una ficha .json por presentacion generada (resumen y esquema, sin archivos ni embeddings)
  out/         los .pptx recien generados, solo para descargarlos (se borra el anterior al volver a generar)

Sin DATA_DIR se usa una carpeta temporal: sirve para probar, pero se pierde al reiniciar el contenedor.
En PCAI, DATA_DIR apunta a un volumen (PVC). USER_TEMPLATES_DIR y OUTPUT_DIR siguen funcionando si se quiere
separar esas dos carpetas.
"""
import os
import tempfile
from pathlib import Path

_env = os.getenv("DATA_DIR")
DATA_DIR = Path(_env) if _env else Path(tempfile.gettempdir()) / "ppt-generator"
PERSISTENT = bool(_env)

TEMPLATES_DIR = Path(os.getenv("USER_TEMPLATES_DIR") or DATA_DIR / "templates")
OUT_DIR = Path(os.getenv("OUTPUT_DIR") or DATA_DIR / "out")
HISTORY_DIR = DATA_DIR / "history"
