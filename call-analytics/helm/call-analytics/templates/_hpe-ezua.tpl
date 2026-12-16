{{/*
Etiquetas que PCAI necesita para reconocer tu app (salen de la guia oficial de
Import Framework). Sin ellas el tile de la app aparece en "Unknown".
*/}}
{{- define "hpe-ezua.labels" -}}
hpe-ezua/app: {{ .Release.Name }}
hpe-ezua/type: vendor-service
{{- end }}
