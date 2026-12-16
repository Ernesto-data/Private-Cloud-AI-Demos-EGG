"""Pantalla de llamadas: subir grabaciones, registrarlas, escucharlas, transcribirlas y evaluarlas."""

import time
from datetime import timezone

import streamlit as st

from analisis import AnalisisError, analizar_sentimiento, resumir
from asr import AsrError, transcribir_pedazos
from audio import AudioError, convertir_a_pcm16k, duracion_s, partir
from checklist import ChecklistError, evaluar_checklist
from config import load_settings
from db import (
    guardar_resultado_checklist,
    guardar_resumen,
    guardar_sentimiento,
    guardar_transcripcion,
    init_db,
    listar_checklists,
    listar_llamadas,
    marcar_error,
    obtener_analisis,
    obtener_checklist,
    obtener_transcripcion,
    registrar_llamada,
    sincronizar_desde_s3,
)
from llm import LlmError
from storage import FORMATOS, bajar_audio, mime_de, subir_audio

st.title("📞 Llamadas")

s = load_settings()
if not s.s3_endpoint or not s.database_url:
    st.warning("Faltan S3_ENDPOINT o DATABASE_URL en el .env.")
    st.stop()


@st.cache_resource
def _preparar_db(_s):
    init_db(_s)
    return True


try:
    _preparar_db(s)
except Exception as e:
    st.error(f"No se pudo preparar Postgres: {type(e).__name__}: {e}")
    st.stop()


def _mmss(segundos: float) -> str:
    m, sec = divmod(int(segundos), 60)
    return f"{m:02d}:{sec:02d}"


def _transcribir(llamada: dict) -> None:
    """Baja el audio, lo convierte, lo parte, lo transcribe por gRPC y guarda el resultado."""
    t0 = time.time()
    with st.status("Transcribiendo...", expanded=True) as estado:
        try:
            st.write("Bajando el audio de S3...")
            datos = bajar_audio(s, llamada["key"])
            st.write("Convirtiendo a 16 kHz mono con ffmpeg...")
            pcm = convertir_a_pcm16k(datos, llamada["key"])
            dur = duracion_s(pcm)
            pedazos = partir(pcm, s.asr_pedazo_s)
            st.write(
                f"Audio de {_mmss(dur)} partido en {len(pedazos)} pedazo(s) de unos {s.asr_pedazo_s} s. "
                "Mandando al STT por gRPC..."
            )
            barra = st.progress(0.0)
            segmentos = transcribir_pedazos(
                s, pedazos, al_avanzar=lambda hechos, total: barra.progress(hechos / total)
            )
            guardar_transcripcion(s, llamada["id"], segmentos, dur)
        except (AudioError, AsrError) as e:
            marcar_error(s, llamada["id"], str(e))
            estado.update(label="No se pudo transcribir", state="error")
            st.session_state["aviso_error"] = str(e)
        except Exception as e:
            marcar_error(s, llamada["id"], f"{type(e).__name__}: {e}")
            estado.update(label="No se pudo transcribir", state="error")
            st.session_state["aviso_error"] = f"{type(e).__name__}: {e}"
        else:
            estado.update(label="Listo", state="complete")
            st.session_state["aviso_ok"] = (
                f"Transcribí {_mmss(dur)} de audio en {time.time() - t0:.1f} s ({len(segmentos)} segmentos)."
            )
    st.rerun()


def _seccion_transcripcion(c: dict, datos: dict | None) -> None:
    if not s.asr_grpc_target:
        st.warning("Falta ASR_GRPC_TARGET en el .env.")
        return
    etiqueta = "Transcribir" if c["status"] in ("subida", "error") else "Volver a transcribir"
    if st.button(etiqueta, type="primary", key=f"transcribir_{c['id']}"):
        _transcribir(c)

    if datos and c["status"] == "error" and datos["error"]:
        st.error(f"El último intento falló: {datos['error']}")
    if datos and datos["segmentos"]:
        st.caption(f"Duración: {_mmss(datos['duracion_s'])}. Segmentos: {len(datos['segmentos'])}.")
        with st.container(height=350, border=True):
            for seg in datos["segmentos"]:
                st.markdown(f"**[{_mmss(seg['inicio'])}]** {seg['texto']}")
        with st.expander("Texto completo (para copiar)"):
            st.text_area("Texto", datos["texto"], height=200, label_visibility="collapsed")
    elif datos and c["status"] in ("transcrita", "analizada"):
        st.info("La transcripción quedó vacía: el STT no detectó voz en este audio.")


ICONOS = {"cumple": "✅", "no_cumple": "❌", "no_aplica": "➖"}


def _mostrar_checklist(previo: dict) -> None:
    resultados = previo["resultados"]
    cumplen = sum(1 for r in resultados if r["resultado"] == "cumple")
    aplican = sum(1 for r in resultados if r["resultado"] != "no_aplica")
    fecha = previo["fecha"].astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    st.markdown(f"### {cumplen} de {aplican} ítems que aplican se cumplen")
    st.caption(f"Plantilla: {previo['nombre']}. Evaluada: {fecha}. Sin aplicar: {len(resultados) - aplican}.")
    for r in resultados:
        st.markdown(f"{ICONOS.get(r['resultado'], '➖')} **{r['item']}**")
        if r.get("evidencia"):
            momento = f" [{_mmss(r['momento_s'])}]" if r.get("momento_s") is not None else ""
            aviso = "" if r.get("verificada") else " ⚠️ esa frase no aparece tal cual en la transcripción"
            st.caption(f"“{r['evidencia']}”{momento}{aviso}")
        elif r["resultado"] == "cumple":
            st.caption("⚠️ El modelo dice que cumple, pero no dio ninguna frase como evidencia.")
        if r.get("nota"):
            st.caption(r["nota"])
    st.caption("Evaluación generada por un LLM. Revisa las frases de evidencia antes de darla por buena.")


def _seccion_checklist(c: dict, datos: dict | None) -> None:
    if not (datos and datos["segmentos"]):
        st.info("Primero transcribe la llamada en la sección Transcripción.")
        return
    if not s.llm_base_url or not s.llm_model:
        st.warning("Faltan LLM_BASE_URL o LLM_MODEL en el .env.")
        return
    try:
        plantillas = listar_checklists(s)
    except Exception as e:
        st.error(f"No se pudieron leer las plantillas: {type(e).__name__}: {e}")
        return

    if not plantillas:
        st.info("Todavía no hay plantillas. Créalas en la pantalla **Checklists**, en el menú de la izquierda.")
    else:
        i = st.selectbox(
            "Plantilla",
            range(len(plantillas)),
            format_func=lambda k: f"{plantillas[k]['name']} ({len(plantillas[k]['items'])} ítems)",
            key=f"plantilla_{c['id']}",
        )
        plantilla = plantillas[i]
        with st.expander("Ver los ítems"):
            for item in plantilla["items"]:
                st.write(f"• {item}")
        if st.button("Evaluar checklist", type="primary", key=f"evaluar_{c['id']}"):
            with st.spinner("El LLM está revisando la llamada..."):
                try:
                    resultados = evaluar_checklist(s, datos["segmentos"], plantilla["items"])
                    guardar_resultado_checklist(s, c["id"], plantilla["name"], resultados)
                except (LlmError, ChecklistError) as e:
                    st.error(str(e))
                    return
                except Exception as e:
                    st.error(f"{type(e).__name__}: {e}")
                    return
            st.rerun()

    previo = obtener_checklist(s, c["id"])
    if previo and previo["resultados"]:
        st.divider()
        _mostrar_checklist(previo)


ESTILO_SENTIMIENTO = {
    "positivo": "🙂 Positivo",
    "neutral": "😐 Neutral",
    "negativo": "🙁 Negativo",
    "mixto": "😕 Mixto",
    "indeterminado": "❔ Sin determinar",
}


def _mostrar_sentimiento(sent: dict, fecha) -> None:
    st.markdown("### Sentimiento")
    col1, col2, col3 = st.columns(3)
    col1.metric("General", ESTILO_SENTIMIENTO.get(sent["general"], sent["general"]))
    col2.metric("Al inicio", ESTILO_SENTIMIENTO.get(sent["inicio"], sent["inicio"]))
    col3.metric("Al final", ESTILO_SENTIMIENTO.get(sent["final"], sent["final"]))
    if sent.get("explicacion"):
        st.write(sent["explicacion"])
    if sent.get("evidencia"):
        momento = f" [{_mmss(sent['momento_s'])}]" if sent.get("momento_s") is not None else ""
        aviso = "" if sent.get("verificada") else " ⚠️ esa frase no aparece tal cual en la transcripción"
        st.caption(f"“{sent['evidencia']}”{momento}{aviso}")
    st.caption("Es el tono de la conversación completa: el audio es mono y no separa a quienes hablan.")


def _mostrar_resumen(res: dict) -> None:
    st.markdown("### Resumen")
    if res.get("motivo"):
        st.markdown(f"**Motivo:** {res['motivo']}")
    st.write(res["resumen"])
    if res.get("resolucion"):
        st.markdown(f"**Cómo terminó:** {res['resolucion']}")
    if res.get("pendientes"):
        st.markdown("**Pendientes:**")
        for p in res["pendientes"]:
            st.write(f"• {p}")


def _seccion_analisis(c: dict, datos: dict | None) -> None:
    if not (datos and datos["segmentos"]):
        st.info("Primero transcribe la llamada en la sección Transcripción.")
        return
    if not s.llm_base_url or not s.llm_model:
        st.warning("Faltan LLM_BASE_URL o LLM_MODEL en el .env.")
        return

    previo = obtener_analisis(s, c["id"])
    etiqueta = "Analizar sentimiento y resumen" if previo["sentimiento"] is None or previo["resumen"] is None else "Volver a analizar"
    if st.button(etiqueta, type="primary", key=f"analizar_{c['id']}"):
        errores = []
        with st.spinner("El LLM está analizando la llamada..."):
            # Cada parte se guarda apenas termina: si una falla, la otra no se pierde.
            for nombre, hacer, guardar in (
                ("Sentimiento", analizar_sentimiento, guardar_sentimiento),
                ("Resumen", resumir, guardar_resumen),
            ):
                try:
                    guardar(s, c["id"], hacer(s, datos["segmentos"]))
                except (LlmError, AnalisisError) as e:
                    errores.append(f"{nombre}: {e}")
                except Exception as e:
                    errores.append(f"{nombre}: {type(e).__name__}: {e}")
        if errores:
            st.session_state["aviso_error"] = "\n\n".join(errores)
        st.rerun()

    if previo["sentimiento"] is not None or previo["resumen"] is not None:
        st.divider()
    if previo["resumen"] is not None:
        _mostrar_resumen(previo["resumen"])
    if previo["sentimiento"] is not None:
        _mostrar_sentimiento(previo["sentimiento"], previo["sentimiento_fecha"])
    if previo["sentimiento"] is not None or previo["resumen"] is not None:
        st.caption("Generado por un LLM. Revisa que coincida con lo que se dice en la transcripción.")


# Mensajes que sobreviven al st.rerun() de arriba.
if "guardados" in st.session_state:
    for nombre in st.session_state.pop("guardados"):
        st.success(f"Guardado: {nombre}", icon="✅")
if "aviso_ok" in st.session_state:
    st.success(st.session_state.pop("aviso_ok"), icon="✅")
if "aviso_error" in st.session_state:
    st.error(st.session_state.pop("aviso_error"), icon="❌")
st.session_state.setdefault("selector", 0)

st.subheader("Subir grabaciones")
archivos = st.file_uploader(
    "Arrastra una o varias grabaciones",
    type=list(FORMATOS),
    accept_multiple_files=True,
    key=f"selector_{st.session_state['selector']}",
)

if archivos and st.button("Guardar", type="primary"):
    guardados = []
    try:
        for f in archivos:
            key = subir_audio(s, f.name, f.getvalue(), f.type)  # 1) al bucket
            registrar_llamada(s, key, f.name, f.size, f.type)  # 2) a la tabla
            guardados.append(f.name)
    except Exception as e:
        st.error(f"No se pudo guardar: {type(e).__name__}: {e}")
        st.caption(
            "Si el audio ya subió a S3 pero no quedó registrado, usa 'Buscar audios nuevos en S3'. "
            "Si el bucket no existe, abre Conexiones: ahí se crea."
        )
    else:
        st.session_state["guardados"] = guardados
        st.session_state["selector"] += 1
        st.rerun()

st.subheader("Llamadas registradas")
if st.button("Buscar audios nuevos en S3"):
    try:
        n = sincronizar_desde_s3(s)
        st.success(f"Se registraron {n} audios nuevos." if n else "No hay audios nuevos en el bucket.")
    except Exception as e:
        st.error(f"No se pudo sincronizar: {type(e).__name__}: {e}")

try:
    llamadas = listar_llamadas(s)
except Exception as e:
    st.error(f"No se pudo leer la tabla: {type(e).__name__}: {e}")
    st.stop()

if not llamadas:
    st.info("Todavía no hay llamadas. Sube una, o usa 'Buscar audios nuevos en S3'.")
    st.stop()

st.dataframe(
    [
        {
            "ID": c["id"],
            "Archivo": c["filename"],
            "Estado": c["status"],
            "Tamaño (MB)": round(c["bytes"] / 1_000_000, 2),
            "Subido (UTC)": c["fecha"].astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        }
        for c in llamadas
    ]
)

elegida = st.selectbox(
    "Elige una llamada",
    range(len(llamadas)),
    format_func=lambda i: f"{llamadas[i]['id']}: {llamadas[i]['filename']} ({llamadas[i]['status']})",
)
if elegida is None:
    st.stop()

c = llamadas[elegida]
try:
    st.audio(bajar_audio(s, c["key"]), format=mime_de(c["key"]))
except Exception as e:
    st.error(f"No se pudo bajar el audio: {type(e).__name__}: {e}")

datos = obtener_transcripcion(s, c["id"])
# Se usa un radio y no pestañas porque conserva la sección elegida después de cada clic.
seccion = st.radio(
    "Sección",
    ["Transcripción", "Checklist", "Sentimiento y resumen"],
    horizontal=True,
    key=f"seccion_{c['id']}",
    label_visibility="collapsed",
)
if seccion == "Transcripción":
    _seccion_transcripcion(c, datos)
elif seccion == "Checklist":
    _seccion_checklist(c, datos)
else:
    _seccion_analisis(c, datos)
