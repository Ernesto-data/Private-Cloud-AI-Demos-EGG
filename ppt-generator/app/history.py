"""Historial: una ficha por presentacion generada.

La ficha guarda lo que sirve para acordarse y para repetir: tema, plantilla, puntos, esquema y un resumen
escrito por el LLM. NO guarda los archivos que subio la persona, ni sus textos, ni embeddings, ni el .pptx.
Es un .json por ficha en HISTORY_DIR; el id de la ficha es el del borrador (12 caracteres hexadecimales).
"""
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

from . import storage

HISTORY_DIR = storage.HISTORY_DIR
ID_RE = re.compile(r"[0-9a-f]{12}")
MAX_SUMMARY_INPUT = 6000       # caracteres de la presentacion que se le muestran al LLM para resumir
EM_DASH = "\u2014"

SYSTEM = ("Eres un editor que resume presentaciones ya hechas. Escribes en el idioma pedido, en prosa corrida, "
          "sin viñetas ni encabezados. Solo usas lo que aparece en el texto. Nunca uses rayas largas.")


def _path(rid: str) -> Path:
    if not ID_RE.fullmatch(rid or ""):
        raise ValueError("id de ficha invalido")
    return HISTORY_DIR / (rid + ".json")


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def load(rid: str):
    try:
        return json.loads(_path(rid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save(rec: dict):
    """Escribe la ficha completa o no la escribe (archivo temporal y reemplazo)."""
    path = _path(rec["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def delete(rid: str) -> bool:
    try:
        _path(rid).unlink()
        return True
    except (OSError, ValueError):
        return False


def list_all() -> list:
    """Las fichas, la mas reciente primero. Las que no se puedan leer se saltan."""
    out = []
    for f in HISTORY_DIR.glob("*.json"):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(rec, dict) and ID_RE.fullmatch(str(rec.get("id", ""))):
                out.append(rec)
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda r: r.get("updated", ""), reverse=True)


def slide_text(content: dict) -> str:
    parts = []
    for v in content.values():
        if isinstance(v, list):
            parts.extend(str(x) for x in v if x)
        elif v:
            parts.append(str(v))
    return " / ".join(parts)


def summary_messages(brief, deck_title: str, filled: list) -> list:
    lines, used = [], 0
    for s in filled:
        t = "%d. %s" % (s.index, slide_text(s.content) or s.purpose)
        if used + len(t) > MAX_SUMMARY_INPUT:
            break
        lines.append(t)
        used += len(t)
    idioma = "inglés" if brief.idioma == "ingles" else "español"
    user = ("Idioma de la respuesta: %s.\nTítulo: %s\nTema: %s\nAudiencia: %s\n\nContenido por diapositiva:\n%s\n\n"
            "Escribe un resumen de 3 a 5 oraciones, en un solo párrafo, de lo que cubre la presentación y para quién es. "
            "No agregues nada que no esté arriba." % (idioma, deck_title, brief.tema, brief.audiencia, "\n".join(lines)))
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def clean_summary(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace(EM_DASH, ", ")).strip()


def summarize(brief, deck_title: str, filled: list, chat) -> str:
    """Una llamada al LLM. Si falla, lanza: quien llama decide si la ficha se guarda sin resumen."""
    res = chat(summary_messages(brief, deck_title, filled), max_tokens=400)
    return clean_summary(getattr(res, "text", ""))


def make_record(draft, template_name: str, deck_title: str, outline_slides: list, rows: list, seconds: float,
                summary: str, summary_error: str = "") -> dict:
    prev = load(draft.id) or {}
    b = draft.brief
    state = {r["index"]: r["state"] for r in rows}
    return {
        "id": draft.id, "created": prev.get("created") or now_iso(), "updated": now_iso(),
        "deck_title": deck_title, "tema": b.tema, "audiencia": b.audiencia, "idioma": b.idioma,
        "n_slides": len(outline_slides), "puntos": list(b.puntos),
        "template_id": draft.template_id, "template_name": template_name,
        "presentador": draft.presentador, "fecha": draft.fecha,
        "files": [p.name for p in draft.parsed_list],
        "context_mode": draft.gathered.mode if draft.gathered else "none",
        "slides": [{"index": s.index, "layout": s.layout, "purpose": s.purpose, "key_points": list(s.key_points),
                    "state": state.get(s.index, "")} for s in outline_slides],
        "stats": {"seconds": int(seconds), "ok": sum(1 for r in rows if r["state"] == "ok"),
                  "warn": sum(1 for r in rows if r["state"] == "warn"), "bad": sum(1 for r in rows if r["state"] == "bad")},
        "summary": summary, "summary_error": summary_error,
    }
