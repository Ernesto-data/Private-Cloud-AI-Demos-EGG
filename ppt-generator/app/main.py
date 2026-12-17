import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .config import Settings
from .diagnostics import explain_error
from .llm import ModelClients
from .vectors import cosine

from .context_routes import make_router

BASE = Path(__file__).parent

settings = Settings.from_env()
clients = ModelClients(settings) if not settings.missing else None

app = FastAPI(title="Generador de presentaciones")
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")

# --- aquí van tus rutas extra (/contexto y /crear) ---
from . import ui_routes
app.include_router(ui_routes.make_router(templates, clients, settings))
app.include_router(make_router(templates, clients, settings))

if not (BASE / "static" / "htmx.min.js").exists():
    print("AVISO: falta app/static/htmx.min.js, revisa el README")

# Frases para probar embeddings: las dos primeras significan lo mismo, la tercera no
PROBE = [
    "El gato duerme en el sofá",
    "Un felino descansa en el sillón",
    "La factura vence el viernes",
]


@app.get("/healthz")
def healthz():
    """Para que Kubernetes sepa que la app esta viva."""
    return {"status": "ok"}


@app.get("/")
def home():
    """La portada es la pantalla de crear presentaciones."""
    return RedirectResponse("/crear")


@app.get("/estado", response_class=HTMLResponse)
def estado(request: Request):
    """La pagina de pruebas de conexion a los modelos (antes vivia en /)."""
    return templates.TemplateResponse(request, "index.html", {"s": settings})

# Estas rutas son "def" y no "async def" a proposito: el cliente de openai es
# sincrono y bloquea. FastAPI corre las rutas "def" en un hilo aparte, asi una
# llamada lenta no congela al resto de la app.
@app.post("/check/llm", response_class=HTMLResponse)
def check_llm(request: Request):
    ctx = {"kind": "llm", "ok": False, "error": "", "hint": ""}
    if clients is None:
        ctx["error"] = "Faltan variables de entorno: " + ", ".join(settings.missing)
    else:
        try:
            r = clients.chat(
                [{"role": "user", "content": "Responde solo con la palabra: listo"}],
                max_tokens=100,
            )
            ctx.update(ok=True, result=r, model=settings.llm.model)
        except Exception as exc:  # aqui si queremos atrapar todo y mostrarlo
            ctx["error"] = f"{type(exc).__name__}: {str(exc)[:400]}"
            ctx["hint"] = explain_error(exc)
    return templates.TemplateResponse(request, "_check_result.html", ctx)


@app.post("/check/embeddings", response_class=HTMLResponse)
def check_embeddings(request: Request):
    ctx = {"kind": "emb", "ok": False, "error": "", "hint": ""}
    if clients is None:
        ctx["error"] = "Faltan variables de entorno: " + ", ".join(settings.missing)
    else:
        try:
            t0 = time.perf_counter()
            vecs = clients.embed(PROBE)
            seconds = time.perf_counter() - t0
            similar = cosine(vecs[0], vecs[1])
            different = cosine(vecs[0], vecs[2])
            ctx.update(
                ok=True,
                model=settings.emb.model,
                seconds=seconds,
                dims=len(vecs[0]),
                pairs=[
                    {"a": PROBE[0], "b": PROBE[1], "label": "Parecidas", "score": similar},
                    {"a": PROBE[0], "b": PROBE[2], "label": "Distintas", "score": different},
                ],
                works=similar > different,
            )
        except Exception as exc:
            ctx["error"] = f"{type(exc).__name__}: {str(exc)[:400]}"
            ctx["hint"] = explain_error(exc)
    return templates.TemplateResponse(request, "_check_result.html", ctx)
