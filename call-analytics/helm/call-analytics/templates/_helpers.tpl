{{/*
Nombre base de todos los objetos del chart.
Es fijo (no lleva el nombre del release) para que las direcciones internas
sean predecibles: por ejemplo, el Postgres sera siempre "call-analytics-postgres".
Consecuencia: solo puedes instalar el chart una vez por namespace.
*/}}
{{- define "call-analytics.name" -}}
{{- .Chart.Name -}}
{{- end }}

{{/*
Etiquetas que llevan todos los objetos.
*/}}
{{- define "call-analytics.labels" -}}
app.kubernetes.io/name: {{ include "call-analytics.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}
{{/*
Etiquetas con las que el Service encuentra a los pods del Deployment.
No cambian nunca durante la vida del Deployment.
*/}}
{{- define "call-analytics.selectorLabels" -}}
app.kubernetes.io/name: {{ include "call-analytics.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}