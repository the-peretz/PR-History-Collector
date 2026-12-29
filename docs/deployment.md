# Deployment

| Environment | Storage and execution | Operator guide |
| --- | --- | --- |
| Workstation | Local volumes, one portal with a subprocess worker, optional PostgreSQL and MCP | [Compose](../deploy/docker/README.md) |
| Coolify | One private HTTPS portal, local jobs and two persistent volumes | [Coolify setup](../deploy/docker/README.md#coolify) |
| Existing Kubernetes cluster | Persistent portal state, shared POSIX history or S3, Jobs and optional CronJobs | [Helm](../deploy/helm/pr-history-collector/README.md) |
| Existing EKS cluster | Terraform provisions a bucket, roles and optional managed indexing, private portal DNS, ACM and secret containers. Helm consumes the output | [AWS setup and teardown](../deploy/terraform/aws/README.md) |

Start with a private network, one repository and a manual collection. For remote portal access configure [TLS and authentication](development/portal-api.md#first-login). Keep a single portal instance per SQLite store. Check worker access to the history store and confirm recovery from a backup before scheduling jobs. Configure MCP and schedules separately or enable the [shared registry](development/portal-api.md#sharing-active-repositories) for repository selection. Operators still supply schedules, identities, model access and credentials.

For [optional AWS integrations](../deploy/terraform/aws/README.md#private-portal-and-credential-synchronization), prepare the zones, internal ALB group and controllers first. Provision the infrastructure, fill credential containers outside Terraform, then install the chart and verify synchronization and routing. Remove dependent Helm resources before cloud teardown.

## Local validation

Run from the checkout root with Docker Compose and Helm installed. These checks validate configuration without installing a release. Use example values in a clean environment. Keep rendered output private.

```sh
docker compose --env-file .env.example --profile '*' config --quiet
PORTAL_DOMAIN=history.example.org docker compose -f deploy/docker/coolify.yml config --quiet
helm lint deploy/helm/pr-history-collector
helm template demo deploy/helm/pr-history-collector > /dev/null
```

For Terraform run the [offline checks](../deploy/terraform/aws/README.md#offline-checks). Rendering and mock tests leave live permissions, storage behavior, model access and billing unverified. Review those in an authorized isolated environment before enabling paid jobs.

## Readiness checks before 1.0

Use an isolated installation and a disposable repository with known merged
PRs. Record the candidate image digest, configuration version, operator,
date, outcome and recovery time privately. Keep private content, identities,
provider responses and credentials out of public issues. Mark skipped rows
as unverified. Set spending limits and authorize any paid checks separately.

| Check | Evidence required |
| --- | --- |
| GitHub App | Collect known PRs with a read-only installation. Confirm identifiers, redaction and counts. Repeat without changes, then merge one fixture PR and verify exactly one new record. |
| Archive | Exercise filesystem and S3 separately. Check an old record before and after recollection, interrupt a backfill, resume it and compare PR numbers and counts against the fixture. Verify the [index permissions](performance.md) before upgrading. |
| Model providers | For each supported deployment of Bedrock and the gateway, mine synthetic examples and embed a test document. Verify the vector length against the configured index, retrieve the fixture, and compare the observed usage with the test budget. A model listing alone cannot pass this check. |
| Review | Confirm readers cannot approve, unapproved guidance stays out of exports and MCP, and an administrator can approve a reviewed hash. Replace the candidate and check that stale downloads fail. |
| Sign-in | With the configured OIDC issuer, sign in as a reader, an administrator and an unassigned test user. Verify write access only for the administrator, rejection of the unassigned user and invalidation on logout. |
| Cluster | Check private ingress and worker identity. Restart the portal with a job in progress, reconcile it with the cluster and verify one terminal result and no duplicate job. Confirm schedules and the shared registry still honor repository scope. |
| Upgrade and rollback | Follow the [migration procedure](migration.md) on a restored backup. Compare repository scope, checkpoints, known records and approval hashes. Restore the previous image and matching snapshots and repeat the comparison before enabling schedules. |

Stop the trial on unexpected access, data loss, duplicate writes or excess
spend. Disable schedules, reconcile external jobs and remove disposable
resources after the trial. Retain only sanitized evidence for the release review.
