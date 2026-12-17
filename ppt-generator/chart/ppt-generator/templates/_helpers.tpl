{{/* Nombre corto del chart */}}
{{- define "ppt-generator.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/* Nombre completo de los recursos: release + chart */}}
{{- define "ppt-generator.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{- define "ppt-generator.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/* Lo que une al Deployment con sus pods y al Service. No cambia nunca (el selector es inmutable) */}}
{{- define "ppt-generator.selectorLabels" -}}
app.kubernetes.io/name: {{ include "ppt-generator.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/* Etiquetas que PCAI busca para mostrar la app como Ready en Tools & Frameworks.
     Sin ellas el mosaico sale "Unknown". Van en TODOS los recursos y en los pods. */}}
{{- define "hpe-ezua.labels" -}}
hpe-ezua/type: vendor-service
hpe-ezua/app: {{ .Chart.Name }}
{{- end }}

{{/* Etiquetas comunes de todos los recursos del chart */}}
{{- define "ppt-generator.labels" -}}
helm.sh/chart: {{ include "ppt-generator.chart" . }}
{{ include "ppt-generator.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{ include "hpe-ezua.labels" . }}
{{- end }}
