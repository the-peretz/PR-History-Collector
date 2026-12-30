# AWS infrastructure for an existing EKS cluster

Use Terraform 1.10+ and a dedicated commercial AWS account or trust boundary. This root creates a new history bucket and three IAM roles. The [Helm chart](../../helm/pr-history-collector/README.md) owns the workloads. No cluster, Kubernetes Secrets or GitHub credentials are provisioned here.

## Offline checks

Run in this directory. Initialization downloads the locked providers. Subsequent checks use local provider schemas and mock plans without AWS credentials.

```sh
terraform fmt -recursive -check
terraform init -backend=false -input=false -lockfile=readonly
terraform validate
terraform test -parallelism=1
```

## Operator setup

1. Verify account and region, an existing cluster with IRSA and an IAM OIDC provider registered for its HTTPS issuer with audience `sts.amazonaws.com`. Copy the issuer from the cluster identity. Reserve a dedicated namespace, an account-unique Helm release name for IAM role naming and an unused bucket name. Use separate deployments for unrelated repositories. Each role can list all object names in this bucket and MCP can read every archived PR. The application allowlist alone cannot isolate tenants.
2. Copy `terraform.tfvars.example` to ignored `terraform.tfvars`. Replace all placeholders. Keep state, plans and overrides private. The default backend writes local state. Configure an encrypted, access-controlled backend with locking outside the history bucket before shared use. Keep credentials in your AWS credential chain.
3. Review permissions and costs with your operator. Provisioning requires IAM role and policy management, reading the OIDC provider, S3 administration and, if selected, Bedrock administration with permission to pass the ingestion role, S3 Vectors and AWS Budgets access. Use your reviewed Terraform workflow to initialize the backend, inspect a plan and provision the resources.
4. After provisioning, combine the generated overlay with private operator values from the chart guide. Use the same release and namespace throughout. Set an immutable image, worker Secret references, GitHub App IDs, portal authentication and storage class. Enforce namespace admission controls on Job creation. Restrict access to node credentials and who can run Pods under each service account.

```sh
umask 077
terraform output -raw helm_values > aws.yaml
chart=../../helm/pr-history-collector
helm lint "$chart" -f operator.yaml -f aws.yaml
helm template demo "$chart" -n history -f operator.yaml -f aws.yaml
```

Review the rendered manifests before following the chart install instructions with both values files. Use explicit repositories from portal jobs or schedules. Both local and Kubernetes portal jobs set `COLLECTOR_PORTAL_JOB=1` for collection. Portal backfills leave the legacy `_config/repos.json` registry untouched because the portal manages repositories in SQLite. Standalone managed backfills retain legacy activation and need separate registry permissions.

The worker can collect records, write index state, save and reuse mined batches and publish candidate rules. Apply the updated policy when upgrading, or mining pays for every batch again. Approve through the portal. CLI approval requires a separate trusted operator identity with equivalent approval and lock permissions. The worker cannot write approval hashes. MCP has read-only history access and stays disabled until configured in Helm.

## Optional services and charges

For managed indexing, confirm availability of Titan Text Embeddings V2, Bedrock Knowledge Bases and S3 Vectors in the selected region. Set `enable_bedrock = true` and a positive `embedding_limit_usd`. The overlay selects managed ingestion and search providers. Enable MCP search separately. Bedrock reads only `kb/` documents and metadata into a 1024-dimensional cosine index. Each sync covers the entire prefix. Review data-sharing rules before ingestion. IAM propagation can delay creation. Check the role trust and permissions before retrying a failed operation.

Only Bedrock's ingestion role may invoke the embedding model by default. For direct Bedrock mining, patch review or pgvector embedding, attach separate operator-managed `bedrock:InvokeModel` permissions to the specific worker or MCP role for the exact model ARNs required. If using inference profiles, review the profile ARN and destination model ARNs and regions. Configure the corresponding Helm model, rates and budgets.

The collector estimates pending embedding spend using its built-in rate. This estimate excludes other charges and can differ from billing. Optional `budget` emails alert at 80% and 100% of actual monthly costs and 100% of forecast monthly costs. The default scope is account-wide. Set `bedrock_only = true` inside `budget` to filter by Amazon Bedrock across all workloads. This excludes other services such as S3. Billing data can lag. Neither control caps AWS charges. Review storage, versions, API requests, vectors, model use, monitoring and budget costs before scheduling work.

## Retention and teardown

Stop schedules, drain Jobs, remove the Helm release and back up the retained portal PVC and history. The bucket uses versioning, SSE-S3, public access blocks and a TLS requirement. There is no automatic expiry. Deleted or replaced objects, including locks, can retain versions and incur costs. Set an approved lifecycle and deletion policy for sensitive repository data.

Disabling managed indexing removes the data source, indexed data, knowledge base and vector infrastructure. Preserve source documents for reindexing. For full removal, review a destroy plan first. To retain history, transfer ownership of the bucket and its protection resources to separate managed state before destroying the stack. To erase it, explicitly empty all versions and delete markers after backup and authorization. Forced bucket deletion is disabled. A failed destroy can still remove protection resources. Verify remaining buckets, policies, versions, indexes, alerts, IAM roles, Secrets and PVCs after teardown.

## Optional operations settings

- Set `operations_email` with managed ingestion to receive SNS email when collection fails, repositories fail, or collector or mining spend guards halt work. Confirm the subscription. Enable `daily_heartbeat` only for daily schedules. The alarm watches for missing collection reports over 26 hourly periods. A collection reporting zero PRs still counts. The dimensionless PRCollector namespace combines workloads in the same account and region.
- Set `account_costs = true` and Helm `portal.accountCosts: true` together to enable administrator access to monthly AWS Cost Explorer data. The IAM permission covers the entire account. The default filter is Amazon Bedrock. Use `portal.costServices` for a comma-separated list of billing service labels. The Costs page requests three months only on demand. Requests may incur fees and results are cached per process for six hours.
- Set `noncurrent_days = 30` only if permanent deletion of superseded versions after 30 days is acceptable. This option also aborts incomplete uploads after seven days. With the default null value Terraform creates no expiration policy.
- Supply `miner_profile_source_arn` to create a tagged Bedrock application inference profile. Use the resulting `miner_profile_arn` as the miner's `AI_MODEL`. Grant invocation on that profile and its underlying models separately, including any destination regions you authorize. Configure pricing and a budget before enabling mining.

## Private portal and credential synchronization

Both options in [terraform.tfvars.example](terraform.tfvars.example) default to null and work independently. Complete these steps alongside operator setup.

1. For `portal_endpoint`, provide an existing internal Application Load Balancer in this region managed by AWS Load Balancer Controller, its exact load balancer name and explicit IngressGroup name. Reserve the host and path. Restrict group membership to trusted writers and restrict listener access to the private network. Check all group rules, including other listeners and wildcard routes. The controller needs permission to manage listeners, certificates, rules, IP targets and health checks. Supply one uniquely named private Route 53 zone associated with the client VPC and the ID of an authoritative **public** zone for DNS validation. Public ACM issuance discloses the hostname in certificate transparency logs. Use a private PKI and the chart's TLS Secret option instead for confidential names.
2. Grant the provisioning identity ELB describe and tag reads, hosted zone lookup and record change/read permissions for both zones, ACM request, describe, tag and delete access and access to check DNS changes. Terraform checks the internal ALB and group tag, creates a private A alias and a public validation CNAME, and waits for ACM validation. Keep the CNAME for renewal. Resolve any pre-existing record ownership before provisioning. The generated portal Ingress uses the validated ARN on HTTPS port 443. TLS ends at the ALB. Restrict backend HTTP access to the load balancer.
3. For `credential_sync`, install External Secrets Operator with v1 CRDs and allow it to request tokens for a new dedicated service account. Reserve its name for Helm. Restrict token requests, Pod creation, Secret reads and edits to ExternalSecret and SecretStore objects in the namespace. Grant Terraform IAM role and inline policy management plus Secrets Manager container create, describe, tag and deletion permissions. Review per-secret and request costs. Omit unused key lists. The generated IRSA role can read all selected containers, with no secret access added to the application IAM roles.
4. After provisioning, have a separate credential administrator with `secretsmanager:PutSecretValue` populate each selected name as a raw string, for example `demo/worker/GITHUB_PRIVATE_KEY_PEM` with the full PEM. Use separate MCP credentials. Keep values out of Terraform, plans, Helm and Git. Use the generated bootstrap file unless you deliberately provide a bootstrap secret. Configure OIDC and enable MCP separately as needed.
5. Install with the generated overlay and check `kubectl -n history get secretstores,externalsecrets,ingress`. Wait for Ready conditions, verify the ALB address, certificate and private HTTPS health endpoint, then restart affected Deployments after initial sync or rotation. Optional secret references can let a Pod start before synchronization. External Secrets refreshes hourly. Environment variables require a new Pod.
6. Before disabling either option, remove dependent routes and sync objects through Helm, or uninstall the release. Verify the listener has detached the certificate before removing ACM. Owner-managed Kubernetes Secrets can disappear when sync objects are removed. Preserve needed credentials separately. Terraform removes the alias and validation record and schedules secret deletion with a 30-day recovery window. Names remain reserved during recovery. Zones, ALB, controllers and cluster stay operator-managed.
