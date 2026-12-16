"""Pantalla de conexiones: prueba que la app llega a Postgres, S3, el LLM y el ASR."""

import streamlit as st

from checks import run_all
from config import load_settings, redact_url

st.title("🔌 Conexiones")
st.caption("Prueba que la app llega a cada servicio")

s = load_settings()


def _donde(url: str, host_incluido: str) -> str:
    """Dice si apuntas al servicio incluido en el stack o a uno externo."""
    if not url:
        return "sin configurar"
    return "incluido" if f"@{host_incluido}:" in url or f"//{host_incluido}:" in url else "externo"


with st.sidebar:
    st.subheader("Configuración activa")
    st.text(f"Postgres: {_donde(s.database_url, 'postgres')}")
    st.code(redact_url(s.database_url), language=None)
    st.text(f"S3: {_donde(s.s3_endpoint, 's3')}")
    st.code(s.s3_endpoint or "(vacío)", language=None)
    st.text(f"Bucket: {s.s3_bucket}")
    st.text(f"LLM: {s.llm_base_url or '(vacío)'}")
    st.text(f"Modelo: {s.llm_model or '(vacío)'}")
    st.text(f"ASR (REST): {s.asr_base_url or '(vacío)'}")
    st.text(f"ASR (gRPC): {s.asr_grpc_target or '(vacío)'}" + (" sin TLS" if s.asr_grpc_target and not s.asr_grpc_tls else ""))
    st.text(f"API keys: LLM {'sí' if s.llm_api_key else 'no'}, ASR {'sí' if s.asr_api_key else 'no'}")

st.button("Volver a probar")  # cualquier clic re-ejecuta el script, y con él las pruebas

with st.spinner("Probando conexiones..."):
    results = run_all(s)

for r in results:
    if r.status == "ok":
        st.success(f"**{r.name}**: {r.detail}", icon="✅")
    elif r.status == "fail":
        st.error(f"**{r.name}**: {r.detail}", icon="❌")
    else:
        st.info(f"**{r.name}**: {r.detail}", icon="➖")

fallas = [r.name for r in results if r.status == "fail"]
if fallas:
    st.warning("Revisa: " + ", ".join(fallas))
else:
    st.success("Todo lo configurado responde.")
