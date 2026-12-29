# PR History Collector

[![CI](https://github.com/the-peretz/PR-History-Collector/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/the-peretz/PR-History-Collector/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/the-peretz/PR-History-Collector)](https://github.com/the-peretz/PR-History-Collector/releases/latest)
[![PyPI](https://img.shields.io/pypi/v/pr-collector)](https://pypi.org/project/pr-collector/)
[![Apache 2.0 license](https://img.shields.io/github/license/the-peretz/PR-History-Collector)](https://github.com/the-peretz/PR-History-Collector/blob/main/LICENSE)

Archive merged GitHub pull requests and turn recurring review feedback into rules your team approves.

[![Three PRs ask for a regression test. A maintainer collects the PRs, mines a rule, checks its evidence and approves it for the next review.](https://raw.githubusercontent.com/the-peretz/PR-History-Collector/main/docs/images/demo.gif)](https://github.com/the-peretz/PR-History-Collector/raw/refs/heads/main/docs/images/demo.mp4)

[Download the 21-second demo in 1080p](https://github.com/the-peretz/PR-History-Collector/raw/refs/heads/main/docs/images/demo.mp4) · [View the portal](https://raw.githubusercontent.com/the-peretz/PR-History-Collector/main/docs/images/dashboard.png)

The silent demo uses sample data and simulated jobs in the real portal. The final PR comment illustrates the optional review advisor.

- **Collect history** with a GitHub App and local disk. Save PRs, reviews, comments and diffs as JSON and Markdown. Resume interrupted runs or collect new merges.
- **Find related changes** with optional search. MCP can search up to 20 authorized repositories.
- **Reuse review feedback** with optional AI rule mining. Check the source PRs before approving a rule. The advisor can post a nonblocking checklist on new PRs. Opt-in expanded AI review covers up to 40 changed files within patch and request limits.

[Data flow diagram](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/architecture.md#data-flow) · [Roadmap](https://github.com/the-peretz/PR-History-Collector/blob/main/ROADMAP.md) · [Discussions](https://github.com/the-peretz/PR-History-Collector/discussions)

[Project site](https://the-peretz.github.io/PR-History-Collector/) · [Latest release and checksums](https://github.com/the-peretz/PR-History-Collector/releases/latest) · [Apache 2.0](https://github.com/the-peretz/PR-History-Collector/blob/main/LICENSE). See [validation results and limitations](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/development/validation.md).

## Install a release

Choose [PyPI](https://pypi.org/project/pr-collector/) for Python 3.12+ on Linux or macOS, or [GHCR](https://github.com/users/the-peretz/packages/container/package/pr-history-collector) for Linux AMD64 and ARM64.

| Install | Command |
| --- | --- |
| Python CLI in a virtual environment | `python -m pip install pr-collector==0.1.2` |
| Python with the web console | `python -m pip install 'pr-collector[portal]==0.1.2'` |
| Container image | `docker pull ghcr.io/the-peretz/pr-history-collector:0.1.2` |

Follow the [distribution guide](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/distribution.md) to verify signatures, start the portal or configure persistent volumes.

For upgrades, [apply the new S3 index permissions](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/performance.md) before switching readers or collectors. The 0.1.2 container uses Alpine Linux and musl. Rebuild any custom native extensions for that runtime.

## Try the examples without credentials

From a checkout with Python 3.12 and uv on Linux or macOS, run

```sh
uv run --frozen python examples/demo.py --output demo-history
```

The first run installs dependencies. The [example datasets](https://github.com/the-peretz/PR-History-Collector/blob/main/examples/README.md) use synthetic reviews and precomputed observations. You can inspect the proposed rules and their source PRs without a GitHub App, cloud account or model key.

## Run the private portal

With Git and Docker Compose installed, clone the project and start the portal on loopback.
The first build downloads the image and dependencies. No credentials are needed to explore the console.

```sh
git clone https://github.com/the-peretz/PR-History-Collector.git
cd PR-History-Collector
umask 077
cp .env.example .env
docker compose up -d --wait
docker compose exec -T portal cat /state/private/bootstrap.secret
```

Read the one-time secret in a private terminal. Open [the console](http://127.0.0.1:8080/)
and use it to create the first administrator. The portal deletes the secret
after setup. Follow [First collection](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/getting-started.md) to mount a
GitHub App key, add a repository and check the saved records, or use the
[standalone CLI](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/getting-started.md#collect-locally).

When jobs finish, run `docker compose --profile '*' down` to stop services
and keep the volumes. Treat history, backups and search results as sensitive.
Redaction can miss secrets.

## Deploy and operate

For a private hosted portal, use the [Coolify template](https://github.com/the-peretz/PR-History-Collector/blob/main/deploy/docker/README.md#coolify)
or [Helm chart](https://github.com/the-peretz/PR-History-Collector/blob/main/deploy/helm/pr-history-collector/README.md). The optional
[AWS stack](https://github.com/the-peretz/PR-History-Collector/blob/main/deploy/terraform/aws/README.md) supports private portal DNS,
ACM validation and credential synchronization on existing infrastructure.
Operators supply the cluster, zones, internal load balancer, controllers and
secret values for these integrations.

The console includes an operator handbook, [Workspace sign-in](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/development/portal-api.md#google-workspace-login),
run reports and cost estimates. Enable the [shared registry](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/development/portal-api.md#sharing-active-repositories)
to let MCP and schedules follow active repositories. Review the
[migration guide](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/migration.md) before importing legacy rules.

## Get involved

Ask setup questions or propose a use case in [Discussions](https://github.com/the-peretz/PR-History-Collector/discussions). For a first contribution, try [describing the social card](https://github.com/the-peretz/PR-History-Collector/issues/6), [documenting offline demo errors](https://github.com/the-peretz/PR-History-Collector/issues/7) or [testing bot classification](https://github.com/the-peretz/PR-History-Collector/issues/8). Each issue explains how to check your change.

## Guides

| Goal | Read |
| --- | --- |
| Understand data flow and permissions | [Architecture](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/architecture.md) · [Security](https://github.com/the-peretz/PR-History-Collector/blob/main/SECURITY.md) |
| Choose mining and embedding models | [LLM gateway and Amazon Bedrock](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/providers.md#llm-gateway-and-bedrock) |
| Configure storage, models and search | [Providers and CLI](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/providers.md) · [Settings](https://github.com/the-peretz/PR-History-Collector/blob/main/.env.example) |
| Use review guidance | [Rules](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/providers.md#mine-and-approve-review-rules) · [Mining reports](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/mining.md) · [MCP](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/providers.md#read-only-mcp-server) · [Actions](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/providers.md#optional-pr-review-advisor) |
| Operate the portal | [Compose](https://github.com/the-peretz/PR-History-Collector/blob/main/deploy/docker/README.md) · [Console and API](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/development/portal-api.md) · [Deployment](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/deployment.md) |
| Recover or upgrade | [Troubleshooting](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/troubleshooting.md) · [Migration](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/migration.md) · [Feature coverage](https://github.com/the-peretz/PR-History-Collector/blob/main/docs/feature-coverage.md) |
| Work on the project | [Contributing](https://github.com/the-peretz/PR-History-Collector/blob/main/CONTRIBUTING.md) · [Conduct](https://github.com/the-peretz/PR-History-Collector/blob/main/CODE_OF_CONDUCT.md) · [Changes](https://github.com/the-peretz/PR-History-Collector/blob/main/CHANGELOG.md) · [Roadmap](https://github.com/the-peretz/PR-History-Collector/blob/main/ROADMAP.md) |
