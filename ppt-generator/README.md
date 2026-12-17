# Generador de presentaciones (on-prem, HPE Private Cloud AI)

App web que arma una presentación de PowerPoint (.pptx) a partir de una plantilla, un contexto escrito y tus documentos (PDF y Word). Los modelos corren en tu propio PCAI: no sale nada a internet.

Probada con **Qwen3.8-27B** (LLM) y **BGE-M3** (embeddings).

## Qué hace

1. **Crear**: eliges la plantilla (viene precargada la HPE Dark, o subes la tuya), escribes el tema, los puntos que sí o sí deben aparecer, quién presenta y la fecha, y subes los PDF y Word.
2. **Esquema**: el LLM propone el índice de diapositivas, con el rol de cada una y las fuentes (archivo y página). Lo puedes editar, quitar diapositivas o regenerarlo.
3. **Llenado**: el LLM llena cada diapositiva y la app arma el PPTX. Ves el avance en vivo y descargas el archivo al terminar.
4. **Historial**: guarda un resumen de cada presentación y te deja reusar sus datos para crear otra.

### Cómo está hecha

Es un pipeline fijo, sin LangChain ni LlamaIndex: cada paso es una función pequeña. El LLM **nunca toca el PPTX**: solo devuelve JSON, y `python-pptx` arma el archivo con los layouts de la plantilla.

- FastAPI + Jinja2 + HTMX (sin CDN, `htmx.min.js` va en `app/static`)
- Plantillas: solo 16:9 de 13.33 x 7.5 pulgadas (`.pptx` o `.potx`)
- Si todo el contexto cabe en la ventana del LLM, se le manda completo. Si no, se buscan los pasajes más relevantes con embeddings.

## Estructura

```
ppt-generator/
  app/                     código de la app (FastAPI)
    data/templates/        plantilla HPE Dark precargada
  chart/ppt-generator/     chart de Helm para PCAI
  Dockerfile
  requirements.txt
  .env.example             variables para correr en local
```

## Variables de entorno

| Variable | Obligatoria | Para qué sirve |
|---|---|---|
| `LLM_BASE_URL` | sí | URL del LLM, termina en `/v1` |
| `LLM_MODEL` | sí | Nombre exacto del modelo |
| `LLM_API_KEY` | sí | Llave del LLM (virtual key de LiteLLM) |
| `EMB_BASE_URL` | sí | URL de embeddings, termina en `/v1` |
| `EMB_MODEL` | sí | Nombre exacto del modelo de embeddings |
| `EMB_API_KEY` | sí | Token del endpoint de embeddings |
| `LLM_THINKING` | no | `false` por defecto. Qwen 3.8 trae el razonamiento prendido y aquí se apaga |
| `TIMEOUT_S` | no | Segundos de espera por llamada (120). Un modelo apagado tarda en arrancar |
| `LLM_MAX_MODEL_LEN` | no | Ventana del LLM en tokens. Normalmente no se pone: la app la detecta con `GET /v1/models` |
| `CA_BUNDLE` | no | Ruta al certificado raíz de PCAI, si los pods no confían en él |
| `FILL_WORKERS` | no | Diapositivas que se llenan en paralelo (3) |
| `DATA_DIR` | no | Dónde guarda plantillas, salidas e historial. Por defecto `/tmp/ppt-generator` |

## Probar en local con Docker

La app corre en tu laptop apuntando a los modelos de PCAI.

```
cp .env.example .env
```

Llena el `.env` con tus URLs, nombres de modelo y llaves. Sin comillas, Docker las toma como parte del valor.

```
docker build -t ppt-generator .
docker run --rm -p 8000:8000 --env-file .env ppt-generator
```

Abre http://localhost:8000. En el menú **Estado** hay dos botones que prueban la conexión al LLM y a los embeddings.

Si falta `app/static/htmx.min.js`:

```
curl -L -o app/static/htmx.min.js https://unpkg.com/htmx.org@2.0.4/dist/htmx.min.js
```

## Construir y subir la imagen

Usa siempre una versión fija (`1.0.1`, `1.0.2`...), nunca `latest`: PCAI puede quedarse con la imagen vieja sin avisar.

```
docker login
docker build -t TU_USUARIO/ppt-generator:1.0.1 .
docker push TU_USUARIO/ppt-generator:1.0.1
```

Cambia `image.repository` e `image.tag` en `chart/ppt-generator/values.yaml` para que apunten a tu imagen.

## Desplegar en PCAI

Necesitas el LLM y los embeddings ya desplegados en PCAI, cada uno con su llave, y `kubectl`, `helm` y Docker en tu laptop.

### 1. Llenar los valores del chart

En `chart/ppt-generator/values.yaml` pon:

```yaml
llm:
  baseUrl: "https://TU-ENDPOINT-DEL-LLM/v1"
  model: "nombre-exacto-del-modelo"
embeddings:
  baseUrl: "https://TU-ENDPOINT-DE-EMBEDDINGS/v1"
  model: "nombre-exacto-del-modelo"
```

Las llaves **no** van aquí. El chart las lee de un Secret.

### 2. Empaquetar el chart

Desde la carpeta `chart`:

```
helm lint ppt-generator
helm package ppt-generator
```

Genera `ppt-generator-0.1.0.tgz`. Si ya existía uno viejo, bórralo antes.

### 3. Crear el Secret con las llaves

En el namespace donde vas a instalar la app. El Secret se llama `ppt-generator-secrets` y lleva dos llaves:

```
kubectl create secret generic ppt-generator-secrets -n TU_NAMESPACE \
  --from-literal=LLM_API_KEY="TU_VIRTUAL_KEY_DEL_LLM" \
  --from-literal=EMB_API_KEY="TU_TOKEN_DE_EMBEDDINGS"
```

Para revisar que quedó, sin mostrar los valores:

```
kubectl describe secret ppt-generator-secrets -n TU_NAMESPACE
```

Debe listar `LLM_API_KEY` y `EMB_API_KEY`. Si usas otros nombres, cámbialos en `secret.name`, `secret.llmKey` y `secret.embKey` del `values.yaml`.

### 4. Importar el chart

1. En PCAI, **Tools & Frameworks** y luego **Import Framework**.
2. Llena nombre, descripción, categoría e ícono.
3. Sube el `.tgz` y elige el namespace del paso 3. Tiene que ser el mismo, porque un Secret solo lo ven los pods de su propio namespace.
4. En **Framework Values** revisa las URLs y los nombres de los modelos.
5. **Review** y **Submit**.

### 5. Abrir la app

Desde el mosaico, con **Open**, o en `https://ppt-generator.<dominio de tu PCAI>`. El chart crea su propio VirtualService y la app queda **sin login**, pensada como demo. Entra a **Estado** para probar la conexión a los modelos.

## Valores del chart que más se tocan

| Valor | Por defecto | Para qué |
|---|---|---|
| `image.tag` | `1.0.0` | Versión de la imagen a desplegar |
| `llm.maxModelLen` | `0` | `0` = la app detecta la ventana sola |
| `fillWorkers` | `3` | Llamadas al LLM en paralelo |
| `timeoutSeconds` | `120` | Espera por llamada al modelo |
| `persistence.enabled` | `false` | `true` monta un PVC en `/data` y guarda ahí plantillas, salidas e historial |
| `tls.caConfigMap` | vacío | Nombre de un ConfigMap con el certificado raíz, si los pods no confían en el de PCAI |
| `ezua.virtualService.timeout` | `600s` | Tope de espera por respuesta (subida de PDFs, esquema) |

## Datos y persistencia

Por defecto la app guarda todo en `/tmp` (un `emptyDir`), así que **se pierde al reiniciar el pod**. Para un demo basta. Si quieres que sobrevivan, pon `persistence.enabled: true`.

La plantilla HPE Dark viene precargada. Las que subas, las salidas y el historial viven en el mismo directorio de datos.

## Actualizar

- **Cambiaste código**: sube una imagen con otra versión, y en PCAI abre el ⋮ de la app, **Configure**, cambia `image.tag` y aplica.
- **Cambiaste el chart**: sube `version` en `Chart.yaml`, vuelve a empaquetar y usa **Update** en el mosaico. PCAI no deja registrar dos veces la misma versión del chart.

## Problemas comunes

| Síntoma | Causa probable |
|---|---|
| Pod en `CreateContainerConfigError` | Falta el Secret `ppt-generator-secrets` en ese namespace |
| La instalación dice que `llm.baseUrl es obligatorio` | Faltan las URLs o los modelos en `values.yaml` |
| Error de certificado al probar los modelos | Los pods no confían en la CA de PCAI. Monta su certificado con `tls.caConfigMap` |
| La prueba del LLM tarda o expira | El modelo estaba apagado. Reintenta, o sube `timeoutSeconds` |
| `docker run` dice que el puerto está ocupado | Usa otro puerto: `-p 8001:8000` |

## Limitaciones conocidas

- **Una sola réplica**: los borradores y el avance del llenado viven en la memoria del proceso.
- **Sin login**: cualquiera con la URL entra. Si lo necesitas, agrega un AuthorizationPolicy de PCAI al chart.
- Las fórmulas salen como texto plano, no como ecuaciones de PowerPoint.
