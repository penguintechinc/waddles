{{- define "libretranslate.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 40 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 40 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "libretranslate.selectorLabels" -}}
app.kubernetes.io/name: {{ .root.Chart.Name }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "libretranslate.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .root.Chart.Name .root.Chart.Version }}
app.kubernetes.io/version: {{ .root.Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .root.Release.Service }}
app.kubernetes.io/part-of: waddles
{{ include "libretranslate.selectorLabels" . }}
{{- end -}}

{{- define "libretranslate.image" -}}
{{- printf "%s:%s@%s" .Values.image.repository .Values.image.tag (required "image.digest is required (pin by digest)" .Values.image.digest) -}}
{{- end -}}

{{- define "libretranslate.url" -}}
{{- printf "http://%s.%s.svc:%d" (include "libretranslate.fullname" .) .Release.Namespace (.Values.service.port | int) -}}
{{- end -}}

{{- define "libretranslate.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.securityContext.runAsUser }}
runAsGroup: {{ .Values.securityContext.runAsGroup }}
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "libretranslate.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: ["ALL"]
{{- end -}}

{{- define "libretranslate.clusterDnsRules" -}}
{{- range $n := until (int .Values.network.clusterDnsMaxDepth) }}
- matchPattern: {{ printf "%s.cluster.local" (repeat (add $n 1 | int) "*." | trimSuffix ".") | quote }}
{{- end }}
{{- end -}}
