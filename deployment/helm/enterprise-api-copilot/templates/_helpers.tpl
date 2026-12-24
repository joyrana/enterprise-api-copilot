{{- define "copilot.name" -}}
{{- printf "%s-copilot" .Release.Name | trunc 50 | trimSuffix "-" -}}
{{- end }}

{{- define "copilot.labels" -}}
app.kubernetes.io/name: enterprise-api-copilot
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
app.kubernetes.io/version: {{ .root.Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .root.Release.Service }}
helm.sh/chart: {{ .root.Chart.Name }}-{{ .root.Chart.Version }}
{{- end }}

{{- define "copilot.selector" -}}
app.kubernetes.io/name: enterprise-api-copilot
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end }}

{{- define "copilot.image" -}}
{{- $v := .root.Values.image -}}
{{- printf "%s/%s:%s" $v.registry .component ($v.tag | default .root.Chart.AppVersion) -}}
{{- end }}

{{- define "copilot.podSecurity" -}}
runAsNonRoot: true
seccompProfile: { type: RuntimeDefault }
{{- end }}

{{- define "copilot.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: { drop: [ALL] }
{{- end }}

{{- define "copilot.secretEnv" -}}
- name: {{ .name }}
  valueFrom:
    secretKeyRef: { name: {{ .root.Values.existingSecret | quote }}, key: {{ .key }} }
{{- end }}

{{- define "copilot.stateDb" -}}
{{- $d := .Values.database -}}
{{- printf "postgresql://%s@%s:%v/%s?sslmode=%s" $d.user $d.host $d.port $d.name $d.sslmode -}}
{{- end }}

{{- /* Fail the install, not the pod, when something required is missing. */ -}}
{{- define "copilot.validate" -}}
{{- if not .Values.existingSecret }}{{ fail "existingSecret is required (see values.yaml for its keys)" }}{{ end -}}
{{- if not .Values.database.host }}{{ fail "database.host is required" }}{{ end -}}
{{- if and (not .Values.auth.local) (not .Values.auth.issuer) }}{{ fail "auth.issuer is required (or auth.local=true for development)" }}{{ end -}}
{{- if and .Values.auth.local .Values.auth.issuer }}{{ fail "choose either auth.local or auth.issuer" }}{{ end -}}
{{- if and .Values.sandbox.enabled (not .Values.sandbox.clientSecret) }}{{ fail "sandbox.clientSecret is required when sandbox.enabled" }}{{ end -}}
{{- range .Values.writeEnvironments }}{{ if not (has . $.Values.environments) }}{{ fail (printf "writeEnvironments: %s is not in environments" .) }}{{ end }}{{ end -}}
{{- end }}
