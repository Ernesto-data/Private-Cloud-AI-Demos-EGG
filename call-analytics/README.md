# Análisis de llamadas (demo)

Sube o toma una llamada, la transcribe, revisa un checklist, analiza el sentimiento y genera un resumen. Se desarrolla y prueba con Docker en la laptop y se despliega en HPE Private Cloud AI (PCAI) con un chart de Helm.

Tres pantallas:

- **Llamadas**: sube grabaciones a S3, las registra en Postgres, las reproduce, las transcribe por gRPC, las evalúa contra un checklist y saca sentimiento y resumen.
- **Checklists**: crea y edita las plantillas (un ítem por línea).
- **Conexiones**: prueba Postgres, S3, LLM y STT.

## Cómo funciona

```
 Navegador
     |
     v
 App (Streamlit, :8501) --------> Postgres   (registro de llamadas, checklists, resultados)
     |      |
     |      +-------------------> S3         (audios; SeaweedFS incluido o uno externo)
     |
     +--> STT  (Parakeet en MLIS, gRPC :50051)   transcripción
     +--> LLM  (endpoint compatible con OpenAI)  checklist, sentimiento, resumen
```

- **Transcripción:** baja el audio de S3, lo convierte con ffmpeg a 16 kHz mono (acepta casi cualquier formato; si es estéreo lo mezcla a mono), lo parte en pedazos de unos 10 s (`ASR_PEDAZO_S`) cortando en pausas y manda cada pedazo al STT por gRPC (modo offline, `Recognize`). El resultado se guarda en Postgres con la hora de cada segmento.
- **Checklist:** manda la transcripción con tiempos y los ítems al LLM, que contesta cumple, no cumple o no aplica y copia la frase que lo prueba. La app comprueba que esa frase exista en la transcripción y de ahí calcula el minuto; si no existe, la marca con una advertencia. Como el audio es mono, no se distingue quién habla.
- **Sentimiento y resumen:** dos llamadas al LLM sobre la misma transcripción. El sentimiento es general, al inicio y al final (positivo, neutral, negativo, mixto o indeterminado) con una frase de respaldo que también se verifica. Cuando una llamada ya tiene checklist, sentimiento y resumen pasa a `analizada`. Si se vuelve a transcribir, se borran los tres resultados porque ya no corresponden.

## Estructura del repositorio

```
app/                    código de la app (Streamlit)
  main.py               router de las tres pantallas
  vistas/               pantallas: llamadas, checklists, conexiones
  asr.py audio.py       transcripción y conversión de audio
  llm.py checklist.py analisis.py   uso del LLM
  db.py storage.py      Postgres y S3
Dockerfile              imagen de la app (python:3.12-slim + ffmpeg, usuario no root)
docker-compose.yml      desarrollo local (app + Postgres + S3 opcionales)
.env.example            variables para desarrollo local
helm/call-analytics/    chart de la app para PCAI
stt-routes/             chart que expone el STT (Services y VirtualServices) en PCAI
```

---

## Desarrollo local

```bash
cp .env.example .env     # ajusta lo que necesites
docker compose up --build
```

Abre http://localhost:8501 y revisa que los servicios salgan en verde en **Conexiones**.

### Postgres y S3: incluidos o externos

La app solo lee `DATABASE_URL` y `S3_ENDPOINT`. Qué hay detrás lo decides en `.env`:

| Quieres | `COMPOSE_PROFILES` | Qué cambias |
|---|---|---|
| Todo incluido | `db,storage` | nada |
| Postgres externo | `storage` | `DATABASE_URL` |
| S3 externo | `db` | `S3_ENDPOINT`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_BUCKET` |
| Todo externo | (vacío) | las dos de arriba |

Después de cambiar `.env`: `docker compose up -d --force-recreate`.

El S3 incluido es SeaweedFS. Su explorador de archivos queda en http://localhost:8888.

### LLM y STT

Siempre son externos, solo son URLs y un token:

- `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`: cualquier endpoint compatible con OpenAI, con `/v1` al final.
- `ASR_GRPC_TARGET` y `ASR_GRPC_TLS`: el camino gRPC por donde se transcriben las grabaciones. La pantalla de Conexiones manda un mensaje vacío a propósito: si Riva contesta "argumento inválido", la ruta, el TLS y el token funcionan.
- `ASR_BASE_URL`: URL base REST del STT, sin `/v1`. Solo se usa para la prueba de salud.
- `ASR_API_KEY`: token de los Model Endpoints de PCAI. Lo usan REST y gRPC.

### Certificado de una CA interna

Si tus endpoints usan una CA interna y ves `CERTIFICATE_VERIFY_FAILED`: copia el `.pem` a `certs/`, pon `CA_BUNDLE=/certs/nombre.pem` en `.env` y corre `docker compose up -d --force-recreate`.

### Comandos útiles

```bash
docker compose logs -f app                  # logs de la app
docker compose exec postgres psql -U calls  # entrar a Postgres
docker compose down                         # apagar (conserva datos)
docker compose down -v                      # apagar y BORRAR datos
```

---

## Despliegue en PCAI

El chart `helm/call-analytics` instala la app, un Postgres y un S3 (SeaweedFS) en el mismo namespace. Se instala desde **Tools & Frameworks > Import Framework**.

### Requisitos

- Un PCAI con MLIS y acceso a tu namespace.
- `kubectl` con permisos sobre ese namespace (por ejemplo desde un notebook).
- Docker y un registry donde puedas subir la imagen (ejemplo: Docker Hub).
- `helm` en tu laptop, solo para validar y empaquetar el chart.

### Orden de despliegue

Todo va en **el mismo namespace**. Las direcciones por defecto del chart dependen de eso.

| # | Qué | Cómo |
|---|---|---|
| 0 | Imagen de la app | `docker build` y `docker push` (ver abajo) |
| 1 | LLM | Un modelo con endpoint compatible con OpenAI (por ejemplo vía LiteLLM). Genera su API Token en Model Endpoints |
| 2 | STT | Desplegar Parakeet ASR en MLIS con el nombre **`stt-service`** |
| 3 | Rutas del STT | Importar el chart `stt-routes` |
| 4 | Secret de tokens | Crearlo con `kubectl` en el namespace de la app |
| 5 | La app | Importar el chart `call-analytics` |

Los pasos 1 a 4 deben existir antes del 5. Sin el Secret del paso 4, el pod de la app se queda en `CreateContainerConfigError`.

#### 0. Construir y subir la imagen

```bash
docker compose build app
docker tag call-analytics-app:latest <tu-usuario>/call-analytics:0.1.0
docker login
docker push <tu-usuario>/call-analytics:0.1.0
```

El tag debe coincidir con `appVersion` de `helm/call-analytics/Chart.yaml` (si `image.tag` va vacío, el chart usa `appVersion`). La imagen solo lleva el código y las dependencias: el `.env` no entra y los tokens se inyectan al correr. Si cambias código, sube otra versión (`0.1.1`) en vez de repetir el mismo tag, porque el nodo puede quedarse con la imagen vieja en caché.

#### 2. STT en MLIS

Desplegar el modelo Parakeet (NIM de Riva) en MLIS con el nombre `stt-service` y `AIOLI_SERVICE_PORT=9000`: la API HTTP de Riva escucha en el 9000 y gRPC en el 50051. Espera a que el InferenceService esté `READY=True`. Los detalles del despliegue están en las notas del STT (`parakeet-asr-mlis.md`).

#### 3. Rutas del STT (`stt-routes`)

Crea dos Services en el namespace que apuntan al pod del STT, más sus VirtualServices:

- `stt-grpc` en el puerto 50051 (gRPC, el que usa la app)
- `stt-http` en el puerto 9000 (REST y WebSocket)

Si tu InferenceService no se llama `stt-service`, cambia `target.isvcName` en `stt-routes/values.yaml`. Empaquétalo desde la carpeta padre y súbelo con Import Framework:

```bash
helm package stt-routes
```

Comprueba que existan:

```bash
kubectl get svc stt-grpc stt-http -n <namespace>
```

#### 4. Secret con los tokens

Los tokens **no** van en el chart ni en el wizard: así no se filtran y puedes rotarlos cuando apagues y prendas modelos. Se crean con `kubectl`. Cada `read -s` se corre **solo, en su propio paso** (si lo pegas junto con más líneas, se come la siguiente línea como token):

```bash
read -s ASR_API_KEY
```

```bash
read -s LLM_API_KEY
```

```bash
kubectl create secret generic call-analytics-credentials -n <namespace> \
  --from-literal=ASR_API_KEY="$ASR_API_KEY" \
  --from-literal=LLM_API_KEY="$LLM_API_KEY"
unset ASR_API_KEY LLM_API_KEY
```

El nombre del Secret es el valor `credentialsSecret` de `values.yaml`.

Para rotar un token (después de volver a generarlo): repite los dos `read -s`, aplica el Secret y reinicia la app:

```bash
kubectl create secret generic call-analytics-credentials -n <namespace> \
  --from-literal=ASR_API_KEY="$ASR_API_KEY" \
  --from-literal=LLM_API_KEY="$LLM_API_KEY" \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl rollout restart deployment/call-analytics -n <namespace>
```

#### 5. La app

Antes de empaquetar, revisa estos valores en `helm/call-analytics/values.yaml`:

| Valor | Qué poner |
|---|---|
| `image.repository` | tu imagen, por ejemplo `<tu-usuario>/call-analytics` |
| `llm.baseUrl` y `llm.model` | tu endpoint del LLM (con `/v1`) y el nombre del modelo |
| `asr.grpcTarget`, `asr.baseUrl` | vacíos usan `stt-grpc` y `stt-http` del mismo namespace; escríbelos solo si tu STT está en otro namespace o se llama distinto |
| `s3.storage.persistent` | ver "Persistencia" más abajo |
| `ezua.virtualService.endpoint` | `call-analytics.${DOMAIN_NAME}`; la plataforma reemplaza el dominio |

Valida y empaqueta (desde la carpeta que contiene `helm/`, no dentro del chart):

```bash
cd helm/call-analytics
helm lint .
helm template . --namespace <namespace>
cd ..
helm package call-analytics
```

Borra cualquier `.tgz` anterior antes de empaquetar. Después importa `call-analytics-0.1.0.tgz` con **Import Framework** en tu namespace.

#### 6. Verificar

```bash
kubectl get pods -n <namespace>
```

Deben aparecer `call-analytics`, `call-analytics-postgres` y `call-analytics-s3` en `2/2 Running` (el segundo contenedor es el sidecar de Istio). Abre la app desde su tile en PCAI (`https://call-analytics.<tu-dominio>`), entra a **Conexiones** y crea el bucket si hace falta con el botón de esa pantalla. Los cuatro checks (Postgres, S3, LLM, STT) deben salir en verde.

### Persistencia

Postgres y el S3 incluido guardan sus datos en un PVC. Cada uno tiene un interruptor:

```yaml
postgres:
  storage:
    persistent: true   # false = emptyDir, se pierden los datos al reiniciar el pod
    size: 5Gi
    storageClass: ""   # vacío = la clase por defecto del cluster
s3:
  storage:
    persistent: true
    size: 10Gi
    storageClass: ""
```

**Limitación probada:** SeaweedFS guarda su índice en una base LevelDB que necesita candados de archivo. En un cluster donde la clase por defecto es NFS sin locks (en el PCAI donde se probó, `nfs-csi`), el pod del S3 entra en `CrashLoopBackOff` con `errno 524` al abrir `/data/filerldb2`. Opciones:

- `s3.storage.persistent: false`: funciona, pero los audios se pierden si el pod del S3 se reinicia. Para una demo es suficiente. Postgres sí arrancó con PVC sobre esa misma clase.
- Poner en `s3.storage.storageClass` una clase con soporte de locks (en ese PCAI existe `nfs-lock`; **no está probada** con este chart).
- Usar un S3 externo (abajo).

El `storageClassName` de un PVC no se puede cambiar una vez creado: para cambiarlo hay que borrar el PVC (con el deployment a cero) y dejar que el chart lo recree. Al desinstalar la app también se borran los PVC y, con ellos, los datos.

### Postgres o S3 externos

El chart solo cambia por valores:

```yaml
postgres:
  enabled: false
  databaseUrl: "postgresql://usuario:password@host:5432/basedatos"
s3:
  enabled: false
  endpoint: "https://mi-s3.example.com"
  bucket: calls
  accessKey: "..."
  secretKey: "..."
```

### Login

El chart se entrega **sin login** (sin `authorizationPolicy`), para que un usuario final de PCAI entre sin estar registrado en GreenLake. Para activar el SSO de PCAI, agrega a `values.yaml` el bloque `ezua.authorizationPolicy` (`namespace: istio-system`, `providerName: oauth2-proxy`, `matchLabels: {istio: ingressgateway}`); el chart genera entonces `templates/ezua/authpolicy.yaml`. Puede requerir que un administrador registre en Keycloak la URL de redirección `https://call-analytics.<dominio>/oauth2/callback`.

### Problemas conocidos

| Síntoma | Causa y solución |
|---|---|
| Pod de la app en `CreateContainerConfigError` | Falta el Secret `call-analytics-credentials`. Créalo (paso 4) |
| Pod del S3 en `CrashLoopBackOff`, log con `errno 524` | El disco NFS no soporta candados. Ver "Persistencia" |
| El tile de la app aparece como "Unknown" en PCAI | Falta la etiqueta `hpe-ezua/app` en algún workload. El chart la agrega con el helper `hpe-ezua.labels` |
| La app no conecta a Postgres justo al instalar | La app arrancó antes que la base. Recarga la página |
| Cambiaste la contraseña de Postgres y la app ya no conecta | La contraseña solo se aplica al inicializar la base. Hay que borrar el PVC de Postgres (se pierden los datos) |
| El STT rechaza el token en Conexiones | Token caducado o de otro modelo. Rota el Secret (paso 4) |
| Todo falló después de apagar y prender modelos | Los tokens cambian. Rota el Secret y reinicia la app |

### Limitaciones conocidas

- **CA interna:** si el LLM se consulta por su URL pública y usa una CA interna, puede aparecer `CERTIFICATE_VERIFY_FAILED`. El valor `caBundle` indica la ruta del `.pem` dentro del contenedor, pero el chart todavía no monta el certificado (ConfigMap `ezaf-root-ca` de PCAI).
- **Streamlit y Istio:** en procesos largos la interfaz puede mostrar "CONNECTING" mientras sigue trabajando.
- **Audio mono:** no se distingue quién habla (agente o cliente). Los audios estéreo se mezclan a mono.

## Seguridad

- `.env` y `certs/` están en `.gitignore` y `.dockerignore`: no los subas.
- Los tokens viven solo en el Secret de Kubernetes. Si alguna vez se pegó un token en un chat, un archivo o un commit, regénéralo.
- Antes de publicar el repositorio, revisa que `values.yaml`, `ws_test.py` y las notas no tengan URLs internas ni nombres de namespace que no quieras exponer.
