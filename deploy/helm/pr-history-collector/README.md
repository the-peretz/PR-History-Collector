# Run on an existing cluster

Use a dedicated namespace, a DNS-label Helm release name, a registry accessible to the cluster and an image built from [the Dockerfile](../../docker/Dockerfile). Replace the placeholder image with your immutable digest. The chart creates internal ClusterIP Services only. Restrict network access and use a trusted TLS proxy plus the matching HTTPS `portal.origin` before exposing the portal. Protect MCP traffic with TLS.

The single portal replica uses a retained ReadWriteOnce PVC for SQLite and bootstrap state, even with S3. Use a storage class that supports SQLite locking, UID/GID 10001 and fsGroup. A non-root init container creates private directories with mode 0700. Filesystem history also needs a shared ReadWriteMany class with POSIX locks, atomic renames and support for OnRootMismatch that preserves private subdirectories on remount. Set `state.storageClass` and `storage.storageClass` separately as needed. Workers never mount portal state. MCP mounts history read-only.

## Install

Create Secrets in the target namespace through your secret manager. Keep credentials out of Helm values, CLI arguments, source control and endpoint URLs. Supply only names and key availability. The portal reports the declared worker keys and cannot check their contents. Missing keys prevent worker Pods from starting.

* `existingSecret` holds `GITHUB_PRIVATE_KEY_PEM` for collection, `PGVECTOR_DSN` for indexing and `OPENAI_API_KEY` for OpenAI. List only available keys under `secretKeys`.
* `portal.existingSecret` can supply `PORTAL_BOOTSTRAP_SECRET` or `OIDC_CLIENT_SECRET`. For OIDC configure `portal.oidc` with `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_ADMIN_SUBJECTS` and `OIDC_READER_SUBJECTS`. Set `portal.auth: oidc` to disable local login after verifying access.
* Optional `mcp.enabled: true` requires `mcp.existingSecret` with `MCP_BEARER_TOKEN` and a comma-separated `mcp.repos` allowlist.

MCP defaults to direct history access. Enable additional features individually using boolean values. MCP uses chart `env` settings independently of portal edits. Additional MCP credentials always come from `mcp.existingSecret`.

* `mcp.search: true` uses `VECTOR_PROVIDER`. For `bedrock`, configure managed S3 ingestion as described below and grant the MCP role retrieval access. For `pgvector`, add a read-only `PGVECTOR_DSN` key, `EMBEDDING_DIMENSIONS` and the embedding model settings.
* `mcp.aiReview: true` enables model review of patches. Configure the AI model settings and `AI_OUTPUT_USD_PER_MILLION`. Review can send redacted changes and retrieved context to the selected provider.
* For each model, use the `AI_` or `EMBEDDING_` prefix with `PROVIDER`, `MODEL`, `BUDGET_USD` and `INPUT_USD_PER_MILLION`. Budgets and rates must be positive. Budgets reset on process restart. Grant model invocation to the MCP role for Bedrock, supply an `OPENAI_API_KEY` key for OpenAI or set an HTTPS `OLLAMA_BASE_URL` for Ollama.

Example operator values for a scheduled collection follow. Omit `cronJobs` to run manually. Schedules use the controller's time zone. Each schedule accepts one lowercase repository and one of `collect`, `mine`, `retry-mine`, `index` or `retry-index`. Scheduled jobs read the chart's non-secret `env` settings independently of portal edits. Supply provider, model, pricing, budgets and dimensions as applicable before enabling paid actions.

```yaml
image: registry.example.org/history:v1
existingSecret: history-worker
secretKeys: [GITHUB_PRIVATE_KEY_PEM]
env:
  GITHUB_APP_ID: "123"
  GITHUB_INSTALLATION_ID: "456"
  SINCE_MONTHS: "12"
cronJobs:
  daily:
    schedule: "0 5 * * *"
    action: collect
    repo: example/widgets
```

From the repository root, after reviewing the rendered output and preparing the namespace, use the following commands.

```sh
chart=deploy/helm/pr-history-collector
helm lint "$chart" -f operator.yaml
helm template demo "$chart" -n history -f operator.yaml
helm upgrade --install demo "$chart" -n history -f operator.yaml --wait --timeout 5m
kubectl -n history port-forward service/demo-portal 8080:8080
```

Open http://127.0.0.1:8080. For the default local login, retrieve the generated bootstrap code privately with `kubectl -n history exec deployment/demo-portal -c portal -- cat /state/private/bootstrap.secret` unless you supplied it. Complete setup and stop port-forwarding when finished.

## LLM gateway

Set `env.AI_PROVIDER` or `env.EMBEDDING_PROVIDER` to `gateway`, supply
`env.GATEWAY_BASE_URL` with an HTTPS API prefix, and configure the
[models and rates](../../../docs/providers.md#llm-gateway-and-bedrock).
Put `GATEWAY_API_KEY` in the worker Secret and list it under `secretKeys`.
For MCP search or AI review using that gateway, also supply the key in
`mcp.existingSecret`. Use a separate token for MCP where possible.

## EKS and permissions

Set `storage.provider: s3`, `storage.bucket` and `storage.region`. Under `serviceAccounts.portal.annotations`, `serviceAccounts.worker.annotations` and `serviceAccounts.mcp.annotations` set `eks.amazonaws.com/role-arn` to each workload's distinct IRSA role. Match each trust policy to the namespace and service account (`demo-portal`, `demo-worker`, `demo-mcp` here). Use read-only history access for MCP, history reads and rule approvals for the portal, and workload-specific history writes and optional model or ingestion grants for workers. Mining workers also need to read and write `rules/org=*/repo=*/asks/*.json` to reuse saved batches. For managed ingestion set `env.INGESTION_PROVIDER` to `bedrock` and supply `KB_ID`, `KB_DATA_SOURCE_ID` and `SPEND_LIMIT_USD`. Verify costs before scheduling jobs.

Only the portal receives Kubernetes API credentials and a Role granting get/create on batch Jobs. Job creation is powerful. Enforce admission controls for allowed images, worker accounts, PVCs and Secret references. Keep unrelated resources outside this namespace. Workers and MCP have no RoleBindings or default API token mounts. IRSA projects its own identity independently.

## Status and cleanup

The portal saves the Job name before submission and reconciles on startup, run listing and subsequent submissions. Each API request has a five-second network timeout. Ambiguous submissions are checked by name without replay. Jobs have a one-hour deadline and no retries. Missing Jobs fail after a 30-second grace period. Overdue Jobs retain the portal slot until the API confirms completion, failure or absence. Restore API connectivity and inspect the Job if status stops updating. Completed portal Jobs expire after one day. Refresh status before expiry to record the outcome.

Stop schedules and let active Jobs finish before uninstalling or switching runners. Inspect `kubectl -n history get jobs` for remaining portal-created Jobs. Run `helm uninstall demo -n history`. Operator Secrets, retained PVCs and external storage remain. Back up the state and history before explicitly removing obsolete claims or deprovisioning cloud resources.

## Optional cluster integrations

These settings are disabled by default. Use a private ingress class with HTTPS enforcement, private DNS and a certificate for the chosen hostname. The example references a TLS Secret that your certificate controller or platform team supplies. To expose MCP, add an `endpoints.mcp` entry in the same format and restrict network access to trusted clients.

```yaml
portal:
  origin: https://history.example.org
endpoints:
  portal:
    host: history.example.org
    ingressClass: private
    tlsSecret: history-tls
existingSecret: history-worker
secretKeys: [GITHUB_PRIVATE_KEY_PEM]
externalSecrets:
  worker:
    store: history
    keys:
      GITHUB_PRIVATE_KEY_PEM: github-app-key
jobPolicy: true
```

The optional External Secrets integration needs the v1 CRD and a namespaced SecretStore. Each remote key must contain one raw value. Use separate `worker`, `portal` and `mcp` entries mapped to distinct Secret names in their corresponding existingSecret settings. The controller owns these generated Secrets. Restart deployments after rotation. Enable `portal.verifyGithub` only if the portal may receive the worker App key to check repository access.

The optional Job admission policy requires Kubernetes 1.30+ and permission to manage cluster-wide validating admission policies and bindings. It matches only this portal identity. It restricts worker images, command prefixes, mounts and Secret references. Enforce restricted Pod Security and network egress controls as well. Render and test in isolation before enabling the portal. Use immutable images and dedicated namespaces. The policy alone cannot prevent misuse of authorized worker credentials.

The [AWS overlay](../../terraform/aws/README.md#private-portal-and-credential-synchronization) can supply an internal ALB group and validated ACM ARN for the portal in place of a TLS Secret. Remove any existing portal endpoint settings before merging this overlay. It can also set `awsSecretStore` to create a dedicated IRSA service account and namespaced SecretStore alongside the ExternalSecrets. Use new target Secret names. Check synchronization before relying on credentials and restart Pods after changes.
