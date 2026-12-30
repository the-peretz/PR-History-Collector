{{- define "history.security" -}}
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  fsGroup: 10001
  fsGroupChangePolicy: OnRootMismatch
  seccompProfile:
    type: RuntimeDefault
{{- end }}

{{- define "history.container" -}}
securityContext:
  allowPrivilegeEscalation: false
  capabilities:
    drop: ["ALL"]
{{- end }}

{{- define "history.storage" -}}
- name: STORAGE_PROVIDER
  value: {{ .Values.storage.provider | quote }}
- name: AWS_REGION
  value: {{ .Values.storage.region | quote }}
- name: AWS_EC2_METADATA_DISABLED
  value: "true"
{{- if eq .Values.storage.provider "filesystem" }}
- name: DATA_DIR
  value: /history/private
{{- else if eq .Values.storage.provider "s3" }}
- name: S3_BUCKET
  value: {{ required "storage.bucket required" .Values.storage.bucket | quote }}
{{- else }}
{{- fail "Unsupported storage.provider" }}
{{- end }}
{{- end }}

{{- define "history.env" -}}
{{- range $key, $value := . }}
- name: {{ $key }}
  value: {{ $value | quote }}
{{- end }}
{{- end }}

{{- define "history.validate" -}}
{{- if not (kindIs "bool" .Values.sharedRegistry) }}{{ fail "sharedRegistry must be a boolean" }}{{ end }}
{{- range $key := list "enabled" "aiReview" "search" }}
{{- if not (kindIs "bool" (get $.Values.mcp $key)) }}{{ fail "MCP opt-ins must be booleans" }}{{ end }}
{{- end }}
{{- if not (regexMatch "^[a-zA-Z0-9][a-zA-Z0-9._:/@-]{0,511}$" .Values.image) }}{{ fail "Invalid image" }}{{ end }}
{{- range $key, $value := .Values.env }}
{{- if not (regexMatch "^(GITHUB_APP_ID|GITHUB_INSTALLATION_ID|SINCE_MONTHS|LEGACY_CI_FIX_MARKER_PREFIX|INGESTION_PROVIDER|KB_ID|KB_DATA_SOURCE_ID|SPEND_LIMIT_USD|MINER_METRICS|MINER_BATCH_SIZE|MIN_SUPPORT|CONSOLIDATE_RULES|VECTOR_PROVIDER|AI_OUTPUT_USD_PER_MILLION|AI_TIMEOUT_SECONDS|EMBEDDING_DIMENSIONS|(AI|EMBEDDING)_(PROVIDER|MODEL|BUDGET_USD|INPUT_USD_PER_MILLION)|(OPENAI|GATEWAY|OLLAMA)_BASE_URL)$" $key) }}
{{- fail "Unsupported env key. Use existing Secrets for credentials." }}
{{- end }}
{{- if and (hasSuffix "_BASE_URL" $key) (not (regexMatch "^https://[A-Za-z0-9.:-]+(/[A-Za-z0-9._~/-]*)?$" (toString $value))) }}
{{- fail "Expected HTTPS model endpoint without credentials" }}
{{- end }}
{{- end }}
{{- range $key, $_ := .Values.portal.oidc }}
{{- if not (has $key (list "OIDC_ISSUER" "OIDC_CLIENT_ID" "OIDC_ADMIN_SUBJECTS" "OIDC_READER_SUBJECTS" "OIDC_GOOGLE_WORKSPACE_DOMAIN" "OIDC_ADMIN_EMAILS")) }}
{{- fail "Invalid OIDC setting" }}
{{- end }}
{{- end }}
{{- range $key := .Values.secretKeys }}
{{- if not (has $key (list "GITHUB_PRIVATE_KEY_PEM" "OPENAI_API_KEY" "GATEWAY_API_KEY" "PGVECTOR_DSN")) }}{{ fail "Invalid worker Secret key" }}{{ end }}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$" $.Values.existingSecret) }}{{ fail "Set existingSecret to a DNS label" }}{{ end }}
{{- end }}
{{- end }}

{{- define "history.mcp" -}}
{{- $env := .Values.env }}
{{- $selected := dict }}
{{- $secrets := list }}
{{- $models := list }}
{{- if .Values.mcp.search }}
{{- if eq $env.VECTOR_PROVIDER "bedrock" }}
{{- if or (ne .Values.storage.provider "s3") (ne $env.INGESTION_PROVIDER "bedrock") (not $env.KB_ID) (not $env.KB_DATA_SOURCE_ID) }}
{{- fail "MCP Bedrock search requires managed S3 ingestion, KB_ID and KB_DATA_SOURCE_ID" }}
{{- end }}
{{- $selected = pick $env "VECTOR_PROVIDER" "INGESTION_PROVIDER" "KB_ID" "KB_DATA_SOURCE_ID" }}
{{- else if eq $env.VECTOR_PROVIDER "pgvector" }}
{{- $_ := set $selected "VECTOR_PROVIDER" "pgvector" }}
{{- $_ := set $selected "EMBEDDING_DIMENSIONS" (required "Set EMBEDDING_DIMENSIONS" $env.EMBEDDING_DIMENSIONS) }}
{{- $secrets = append $secrets "PGVECTOR_DSN" }}
{{- $models = append $models "EMBEDDING" }}
{{- else }}
{{- fail "MCP search requires VECTOR_PROVIDER=bedrock or pgvector" }}
{{- end }}
{{- end }}
{{- if .Values.mcp.aiReview }}
{{- $_ := set $selected "ENABLE_AI_REVIEW" "true" }}
{{- $_ := set $selected "AI_OUTPUT_USD_PER_MILLION" (required "Set AI_OUTPUT_USD_PER_MILLION" $env.AI_OUTPUT_USD_PER_MILLION) }}
{{- $models = append $models "AI" }}
{{- end }}
{{- range $prefix := $models }}
{{- $provider := get $env (printf "%s_PROVIDER" $prefix) }}
{{- if not (has $provider (list "bedrock" "openai" "gateway" "ollama")) }}{{ fail "Unsupported MCP model provider" }}{{ end }}
{{- range $suffix := list "PROVIDER" "MODEL" "BUDGET_USD" "INPUT_USD_PER_MILLION" }}
{{- $key := printf "%s_%s" $prefix $suffix }}
{{- $_ := set $selected $key (required (printf "Set %s" $key) (get $env $key)) }}
{{- end }}
{{- if eq $provider "gateway" }}
{{- $secrets = append $secrets "GATEWAY_API_KEY" }}
{{- $_ := set $selected "GATEWAY_BASE_URL" (required "Set GATEWAY_BASE_URL" $env.GATEWAY_BASE_URL) }}
{{- else if eq $provider "openai" }}
{{- $secrets = append $secrets "OPENAI_API_KEY" }}
{{- with $env.OPENAI_BASE_URL }}{{- $_ := set $selected "OPENAI_BASE_URL" . }}{{- end }}
{{- else if eq $provider "ollama" }}
{{- $_ := set $selected "OLLAMA_BASE_URL" (required "Set OLLAMA_BASE_URL" $env.OLLAMA_BASE_URL) }}
{{- end }}
{{- end }}
{{- include "history.env" $selected }}
{{- range $key := uniq $secrets }}
- name: {{ $key }}
  valueFrom:
    secretKeyRef: {name: {{ $.Values.mcp.existingSecret | quote }}, key: {{ $key }}}
{{- end }}
{{- end }}
