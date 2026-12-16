"""Punto de entrada. Solo define las pantallas; cada una vive en app/vistas/."""

import streamlit as st

st.set_page_config(page_title="Análisis de llamadas", page_icon="📞", layout="wide")

pantalla = st.navigation(
    [
        st.Page("vistas/llamadas.py", title="Llamadas", icon="📞", default=True),
        st.Page("vistas/checklists.py", title="Checklists", icon="✅"),
        st.Page("vistas/conexiones.py", title="Conexiones", icon="🔌"),
    ]
)
pantalla.run()
