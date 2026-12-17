"""Paso 7: /historial. Lista las presentaciones generadas (fichas JSON), las deja borrar y reusar sus datos.

Rutas:
  GET  /historial                 la pagina
  POST /historial/<id>/borrar     borra una ficha y regresa la lista
Reusar es un enlace a /crear?reusar=<id> (lo atiende ui_routes).
"""
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from . import history, storage

ROLE_STATE = {"ok": "ok", "warn": "con avisos", "bad": "con problemas"}


def view(rec: dict) -> dict:
    """Lo que necesita la plantilla de una ficha."""
    rec = dict(rec)
    rec["when"] = (rec.get("updated") or "").replace("T", " ")[:16]
    rec["idioma_label"] = "inglés" if rec.get("idioma") == "ingles" else "español"
    return rec


def make_router(templates, clients, settings) -> APIRouter:
    router = APIRouter()

    def ctx() -> dict:
        return {"items": [view(r) for r in history.list_all()], "data_dir": str(storage.DATA_DIR),
                "persistent": storage.PERSISTENT}

    @router.get("/historial", response_class=HTMLResponse)
    def page(request: Request):
        return templates.TemplateResponse(request, "historial.html", ctx())

    @router.post("/historial/{rec_id}/borrar", response_class=HTMLResponse)
    def remove(request: Request, rec_id: str):
        history.delete(rec_id)
        return templates.TemplateResponse(request, "_historial_lista.html", ctx())

    return router
