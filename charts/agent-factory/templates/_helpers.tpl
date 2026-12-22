{{- define "af.name" -}}
{{- printf "%s-agent-factory" .Release.Name | trunc 49 | trimSuffix "-" -}}
{{- end -}}

{{- define "af.image" -}}
{{- if .Values.localFixture -}}
local/agent-factory:ci
{{- else -}}
{{- if not (regexMatch "^sha256:[a-f0-9]{64}$" .Values.image.digest) -}}
{{- fail "image.digest must be a pinned sha256 digest" -}}
{{- end -}}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest -}}
{{- end -}}
{{- end -}}

{{- define "af.pod" -}}
automountServiceAccountToken: false
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  seccompProfile:
    type: RuntimeDefault
volumes:
  - name: tmp
    emptyDir:
      sizeLimit: 32Mi
{{- end -}}

{{- define "af.container" -}}
image: {{ include "af.image" . | quote }}
imagePullPolicy: {{ ternary "Never" "IfNotPresent" .Values.localFixture }}
securityContext:
  readOnlyRootFilesystem: true
  allowPrivilegeEscalation: false
  capabilities:
    drop: ["ALL"]
volumeMounts:
  - name: tmp
    mountPath: /tmp
resources:
  {{- toYaml .Values.resources | nindent 2 }}
{{- end -}}
