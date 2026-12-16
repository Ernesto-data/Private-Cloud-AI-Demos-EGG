"""Pantalla de checklists: las plantillas contra las que se revisa cada llamada."""

import streamlit as st

from config import load_settings
from db import borrar_checklist, guardar_checklist, init_db, listar_checklists

st.title("✅ Checklists")
st.caption("Cada plantilla es una lista de puntos que debe cumplir una llamada. Escribe un ítem por línea.")

s = load_settings()
if not s.database_url:
    st.warning("Falta DATABASE_URL en el .env.")
    st.stop()

EJEMPLO_NOMBRE = "Atención al cliente (ejemplo)"
EJEMPLO_ITEMS = [
    "Se saluda y se presenta",
    "Se identifica el motivo de la llamada",
    "Se confirman datos para identificar a la persona",
    "Se da una solución o un siguiente paso claro",
    "Se despide con cordialidad",
]


@st.cache_resource
def _preparar_db(_s):
    init_db(_s)
    return True


try:
    _preparar_db(s)
    plantillas = listar_checklists(s)
except Exception as e:
    st.error(f"No se pudo leer Postgres: {type(e).__name__}: {e}")
    st.stop()

# Mensaje que sobrevive al st.rerun() de los botones.
if "aviso_checklist" in st.session_state:
    st.success(st.session_state.pop("aviso_checklist"), icon="✅")
# Limpiar el formulario de "nueva plantilla" tiene que pasar antes de dibujar sus campos.
if st.session_state.pop("limpiar_nueva", False):
    st.session_state["nombre_nueva"] = ""
    st.session_state["items_nueva"] = ""

if not plantillas:
    st.info("Todavía no tienes plantillas.")
    if st.button("Crear la plantilla de ejemplo"):
        guardar_checklist(s, EJEMPLO_NOMBRE, EJEMPLO_ITEMS)
        st.session_state["aviso_checklist"] = f"Creada: {EJEMPLO_NOMBRE}"
        st.rerun()

opciones = ["➕ Nueva plantilla"] + [p["name"] for p in plantillas]
elegida = st.selectbox("Plantilla", range(len(opciones)), format_func=lambda i: opciones[i])
actual = plantillas[elegida - 1] if elegida > 0 else None
clave = f"{actual['id']}" if actual else "nueva"

nombre = st.text_input("Nombre", value=actual["name"] if actual else "", key=f"nombre_{clave}")
texto = st.text_area(
    "Ítems (uno por línea)",
    value="\n".join(actual["items"]) if actual else "",
    height=260,
    key=f"items_{clave}",
    help="Escríbelos como algo que debe cumplirse: 'Se saluda y se presenta', 'Se ofrece una alternativa'...",
)

izquierda, derecha = st.columns(2)
if izquierda.button("Guardar", type="primary"):
    items = [linea.strip() for linea in texto.splitlines() if linea.strip()]
    if not nombre.strip():
        st.error("Ponle un nombre a la plantilla.")
    elif not items:
        st.error("Escribe al menos un ítem.")
    else:
        try:
            guardar_checklist(s, nombre.strip(), items, id=actual["id"] if actual else None)
        except Exception as e:
            st.error(f"No se pudo guardar: {type(e).__name__}: {e}")
        else:
            st.session_state["aviso_checklist"] = f"Guardada: {nombre.strip()} ({len(items)} ítems)"
            if actual is None:
                st.session_state["limpiar_nueva"] = True
            st.rerun()

if actual is not None:
    with derecha:
        seguro = st.checkbox("Sí, borrar esta plantilla", key=f"borrar_{clave}")
        if st.button("Borrar", disabled=not seguro):
            borrar_checklist(s, actual["id"])
            st.session_state["aviso_checklist"] = f"Borrada: {actual['name']}"
            st.rerun()
