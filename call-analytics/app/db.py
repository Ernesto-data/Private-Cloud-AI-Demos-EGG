"""Postgres: la tabla de llamadas.

Cada grabación que sube la app (o que ya estaba en S3) se registra aquí.
La misma fila guarda la transcripción, el checklist, el sentimiento y el
resumen de cada llamada.
"""

from datetime import datetime

from config import Settings
from storage import PREFIJO, listar_audios, mime_de

# Estados por los que va a pasar una llamada. Hoy solo usamos el primero.
#   subida -> transcrita -> analizada   (o "error")
ESTADO_INICIAL = "subida"

SCHEMA = """
create table if not exists calls (
    id           bigserial primary key,
    s3_key       text not null unique,
    filename     text not null,
    size_bytes   bigint not null,
    content_type text,
    status       text not null default 'subida',
    uploaded_at  timestamptz not null default now()
)
"""

# Columnas que se agregan después de crear la tabla. "if not exists" hace que
# se pueda correr siempre: si ya están, no pasa nada. Así la tabla crece paso a
# paso sin borrar tus datos.
_COLUMNAS_TRANSCRIPCION = """
alter table calls
    add column if not exists transcript    text,
    add column if not exists segments      jsonb,
    add column if not exists duration_s    real,
    add column if not exists transcribed_at timestamptz,
    add column if not exists error         text
"""

_TABLA_CHECKLISTS = """
create table if not exists checklists (
    id          bigserial primary key,
    name        text not null unique,
    items       jsonb not null,
    updated_at  timestamptz not null default now()
)
"""

_COLUMNAS_CHECKLIST = """
alter table calls
    add column if not exists checklist_name text,
    add column if not exists checklist      jsonb,
    add column if not exists checklist_at   timestamptz
"""

_COLUMNAS_ANALISIS = """
alter table calls
    add column if not exists sentiment    jsonb,
    add column if not exists sentiment_at timestamptz,
    add column if not exists summary      jsonb,
    add column if not exists summary_at   timestamptz
"""

# Pasa la llamada a 'analizada' cuando ya tiene checklist, sentimiento y resumen.
_COMPLETAR = """
update calls set status = 'analizada'
where id = %s and status = 'transcrita'
  and checklist is not null and sentiment is not null and summary is not null
"""

_INSERT = """
insert into calls (s3_key, filename, size_bytes, content_type, uploaded_at)
values (%s, %s, %s, %s, coalesce(%s::timestamptz, now()))
on conflict (s3_key) do nothing
returning id
"""

_SELECT = """
select id, s3_key, filename, size_bytes, status, uploaded_at
from calls
order by uploaded_at desc, id desc
"""


def conectar(s: Settings):
    import psycopg

    return psycopg.connect(s.database_url, connect_timeout=5)


def init_db(s: Settings) -> None:
    """Crea la tabla si no existe. Se puede correr las veces que quieras."""
    with conectar(s) as conn:
        conn.execute(SCHEMA)
        conn.execute(_COLUMNAS_TRANSCRIPCION)
        conn.execute(_TABLA_CHECKLISTS)
        conn.execute(_COLUMNAS_CHECKLIST)
        conn.execute(_COLUMNAS_ANALISIS)


def _registrar(conn, key: str, filename: str, size: int, content_type: str | None, fecha: datetime | None):
    fila = conn.execute(_INSERT, (key, filename, size, content_type, fecha)).fetchone()
    return fila[0] if fila else None


def registrar_llamada(
    s: Settings, key: str, filename: str, size: int, content_type: str | None = None, fecha: datetime | None = None
) -> int | None:
    """Guarda la llamada. Devuelve su id, o None si esa clave de S3 ya estaba registrada."""
    with conectar(s) as conn:
        return _registrar(conn, key, filename, size, content_type, fecha)


def listar_llamadas(s: Settings) -> list[dict]:
    """Las llamadas registradas, la más reciente primero."""
    columnas = ("id", "key", "filename", "bytes", "status", "fecha")
    with conectar(s) as conn:
        return [dict(zip(columnas, fila)) for fila in conn.execute(_SELECT).fetchall()]


def guardar_transcripcion(s: Settings, call_id: int, segmentos: list[dict], duracion_s: float) -> None:
    """Guarda la transcripción y pasa la llamada a 'transcrita'. Borra checklist, sentimiento y resumen anteriores."""
    from psycopg.types.json import Jsonb

    texto = " ".join(seg["texto"] for seg in segmentos)
    with conectar(s) as conn:
        conn.execute(
            "update calls set status = 'transcrita', transcript = %s, segments = %s, "
            "duration_s = %s, transcribed_at = now(), error = null, "
            "checklist_name = null, checklist = null, checklist_at = null, "
            "sentiment = null, sentiment_at = null, summary = null, summary_at = null "
            "where id = %s",
            (texto, Jsonb(segmentos), duracion_s, call_id),
        )


def marcar_error(s: Settings, call_id: int, mensaje: str) -> None:
    with conectar(s) as conn:
        conn.execute("update calls set status = 'error', error = %s where id = %s", (mensaje[:500], call_id))


def obtener_transcripcion(s: Settings, call_id: int) -> dict | None:
    with conectar(s) as conn:
        fila = conn.execute(
            "select transcript, segments, duration_s, transcribed_at, error from calls where id = %s",
            (call_id,),
        ).fetchone()
    if fila is None:
        return None
    return dict(zip(("texto", "segmentos", "duracion_s", "fecha", "error"), fila))


def listar_checklists(s: Settings) -> list[dict]:
    """Las plantillas de checklist, ordenadas por nombre."""
    with conectar(s) as conn:
        filas = conn.execute("select id, name, items from checklists order by name").fetchall()
    return [{"id": f[0], "name": f[1], "items": f[2]} for f in filas]


def guardar_checklist(s: Settings, nombre: str, items: list[str], id: int | None = None) -> int:
    """Crea una plantilla (o la actualiza si ya existe ese nombre). Con id, edita esa plantilla y permite renombrarla."""
    from psycopg.types.json import Jsonb

    with conectar(s) as conn:
        if id is not None:
            conn.execute(
                "update checklists set name = %s, items = %s, updated_at = now() where id = %s",
                (nombre, Jsonb(items), id),
            )
            return id
        fila = conn.execute(
            "insert into checklists (name, items) values (%s, %s) "
            "on conflict (name) do update set items = excluded.items, updated_at = now() returning id",
            (nombre, Jsonb(items)),
        ).fetchone()
        return fila[0]


def borrar_checklist(s: Settings, id: int) -> None:
    with conectar(s) as conn:
        conn.execute("delete from checklists where id = %s", (id,))


def guardar_resultado_checklist(s: Settings, call_id: int, nombre: str, resultados: list[dict]) -> None:
    from psycopg.types.json import Jsonb

    with conectar(s) as conn:
        conn.execute(
            "update calls set checklist_name = %s, checklist = %s, checklist_at = now() where id = %s",
            (nombre, Jsonb(resultados), call_id),
        )
        conn.execute(_COMPLETAR, (call_id,))


def obtener_checklist(s: Settings, call_id: int) -> dict | None:
    """El último checklist evaluado para esa llamada, o None si no hay."""
    with conectar(s) as conn:
        fila = conn.execute(
            "select checklist_name, checklist, checklist_at from calls where id = %s", (call_id,)
        ).fetchone()
    if fila is None or fila[1] is None:
        return None
    return dict(zip(("nombre", "resultados", "fecha"), fila))


def guardar_sentimiento(s: Settings, call_id: int, sentimiento: dict) -> None:
    from psycopg.types.json import Jsonb

    with conectar(s) as conn:
        conn.execute(
            "update calls set sentiment = %s, sentiment_at = now() where id = %s",
            (Jsonb(sentimiento), call_id),
        )
        conn.execute(_COMPLETAR, (call_id,))


def guardar_resumen(s: Settings, call_id: int, resumen: dict) -> None:
    from psycopg.types.json import Jsonb

    with conectar(s) as conn:
        conn.execute(
            "update calls set summary = %s, summary_at = now() where id = %s",
            (Jsonb(resumen), call_id),
        )
        conn.execute(_COMPLETAR, (call_id,))


def obtener_analisis(s: Settings, call_id: int) -> dict:
    """Sentimiento y resumen guardados de la llamada (cada uno es None si todavía no existe)."""
    with conectar(s) as conn:
        fila = conn.execute(
            "select sentiment, sentiment_at, summary, summary_at from calls where id = %s", (call_id,)
        ).fetchone()
    if fila is None:
        fila = (None, None, None, None)
    return dict(zip(("sentimiento", "sentimiento_fecha", "resumen", "resumen_fecha"), fila))


def sincronizar_desde_s3(s: Settings) -> int:
    """Registra los audios que están en el bucket pero no en la tabla. Devuelve cuántos agregó.

    Sirve para audios que alguien dejó directo en S3 (la app los "toma del storage").
    """
    audios = listar_audios(s)
    nuevos = 0
    with conectar(s) as conn:
        for a in audios:
            nombre = a["key"].removeprefix(PREFIJO)
            if _registrar(conn, a["key"], nombre, a["bytes"], mime_de(a["key"]), a["fecha"]) is not None:
                nuevos += 1
    return nuevos
