# Local Docker Compose guide

Follow the [first login instructions](../../README.md#run-the-private-portal)
from the checkout root. Use the numeric loopback address in the browser.
To change the port, set `PORTAL_PORT` in `.env`, run `docker compose up -d`
and use that port in the URL. Keep access to Docker and the Compose
network private. The app listens on all interfaces inside its container.

Compose fixes storage to the local filesystem and disables managed ingestion.
It passes selected settings from the shell or `.env` to each container.
Check exported variables first since they can override file values.
Saved portal fields take precedence over environment defaults. Run
`docker compose up -d` again after changing the environment. Use
`docker compose up -d --build` after source updates.

## Mount the GitHub App key

Keep credentials outside the repository. Values supplied directly in the
environment can be read through Docker inspection and rendered Compose
configuration. For a file mount, leave `GITHUB_PRIVATE_KEY_PEM` blank, unset
it in the shell and add a local `docker-compose.override.yml` like this.

```yaml
services:
  portal:
    secrets: [github_key]
    environment:
      GITHUB_PRIVATE_KEY_PEM_FILE: /run/secrets/github_key
secrets:
  github_key:
    file: ${HOME}/.config/pr-collector/app.pem
```

Ensure UID 10001 can read the mounted file, for example with a user ACL on
Linux. Keep it inaccessible to other users. Recreate the service with
`docker compose up -d --force-recreate portal` and check credential presence
under **Providers**. Repeat for `GATEWAY_API_KEY_FILE`, `OPENAI_API_KEY_FILE` or `PGVECTOR_DSN_FILE`
with separate secrets. A mounted file takes precedence over a direct value.
See the [console guide](../../docs/development/portal-api.md#using-the-console)
for configuration and job recovery.

## Optional PostgreSQL

Generate a password with `openssl rand -hex 32` and set `POSTGRES_PASSWORD`
in the private `.env` before first startup. Set the portal DSN using
`postgresql://postgres:<password>@postgres:5432/pr_history`, replacing the
placeholder with the same hex value. Use the secret mount above or
`PGVECTOR_DSN` in `.env`. Run `docker compose --profile pgvector up -d --wait`.
PostgreSQL has no published host port. Changing the environment after
database initialization does not rotate the database password.

In **Providers**, select pgvector, configure an embedding provider, model,
dimensions and applicable rates and budget, then save. Initialize the index
before indexing collected records. Embedding calls may incur charges.

## Optional MCP reader

Set `REPOS` in `.env` to the comma-separated owner/name list clients may
read, independent of the portal repository list. Set `MCP_BEARER_TOKEN` to
a separate random value generated with `openssl rand -hex 32`. Run
`docker compose --profile mcp up -d --wait`. Connect to
`http://127.0.0.1:8000/mcp` with bearer authentication. Set `MCP_PORT` to
change the host port. The health check verifies unauthenticated requests
receive HTTP 401.

This profile reads local history and approved rules through a read-only
mount. Semantic search and AI review are disabled. To enable both optional
services, pass `--profile pgvector --profile mcp` on the same command.

### Opt into semantic search

After initializing and populating the index, add the following `mcp` service
settings under `services` in `docker-compose.override.yml`. Use a separate
`MCP_PGVECTOR_DSN` for a database role with SELECT access to `pr_embedding`
and `pr_chunks`. Set the embedding fields in `.env` to match the indexed
provider, model, endpoint and dimensions. The reader cannot access portal
settings. For OpenAI, set `MCP_OPENAI_API_KEY` for the reader. For a gateway,
set `MCP_GATEWAY_API_KEY`. Omit the key lines for providers you do not use,
including both for Ollama. Search queries go to the configured embedding provider.

```yaml
services:
  mcp:
    environment:
      VECTOR_PROVIDER: pgvector
      PGVECTOR_DSN: ${MCP_PGVECTOR_DSN}
      EMBEDDING_PROVIDER:
      EMBEDDING_MODEL:
      EMBEDDING_DIMENSIONS:
      EMBEDDING_BUDGET_USD:
      EMBEDDING_INPUT_USD_PER_MILLION:
      OPENAI_BASE_URL:
      OPENAI_API_KEY: ${MCP_OPENAI_API_KEY}
      GATEWAY_BASE_URL:
      GATEWAY_API_KEY: ${MCP_GATEWAY_API_KEY}
      OLLAMA_BASE_URL:
```

Recreate the services with `docker compose --profile pgvector --profile mcp up -d --wait`.

## Persistence and shutdown

The `state` volume stores users, settings and runs under `/state/private`.
The `history` volume stores collected data under `/history/private`.
Docker populates new volumes with mode 0700 directories owned by UID 10001.
Run one portal per state volume. The optional `database` volume stores
PostgreSQL data.

Wait for active jobs to finish, then run `docker compose --profile '*' down`
to stop the stack while retaining its volumes. Back up all volumes while
stopped. Use the same project name and profiles to start again. Adding
`--volumes` to the shutdown command permanently deletes this project's data.

## Coolify

Use the [Coolify Compose template](coolify.yml) for a single portal with local subprocess jobs and filesystem history. SQLite lives in the state volume. This template has no database service, MCP server or published host ports.

1. Create a Git-backed application with the Docker Compose build pack. Select a reviewed revision, keep the repository root as base directory and set the Compose file location to `/deploy/docker/coolify.yml`. Preserve the Compose file's relative build context so `../..` resolves to the checkout root. Disable preview deployments and overlapping rollouts for this stateful service.
2. Point private DNS at the Coolify proxy. Set the runtime variable `PORTAL_DOMAIN` to the hostname alone, for example `history.example.org`. Assign the portal domain `https://history.example.org:8080` in Coolify to route HTTPS to container port 8080. The browser origin is `https://history.example.org`. Enforce HTTPS, install a trusted certificate, restrict access to your private network and rate-limit login. Keep the container network private too.
3. Deploy one replica. Check `/healthz` through the HTTPS origin. In a private container terminal run `cat /state/private/bootstrap.secret`. Use the one-time value at the same origin to create the first administrator. Avoid deployment logs and shared terminals. Confirm the file disappears and login survives a restart.
4. For collection, supply the full multiline PEM as a protected runtime variable `GITHUB_PRIVATE_KEY_PEM`, preserving newlines. Restrict access to container inspection and rendered configuration. Redeploy and enter the App and installation IDs under **Providers**. Follow [First collection](../../docs/getting-started.md) for repository permissions and a trial run.
5. Keep both named volumes across deployments. Empty Docker volumes inherit mode 0700 private directories owned by UID/GID 10001. Drain jobs and stop the service before backing up or restoring both volumes together. Verify ownership and data on restore. Keep the volumes when removing the app until retention and deletion have been reviewed.

Check the template locally without secrets or a running Docker daemon.

```sh
PORTAL_DOMAIN=history.example.org docker compose -f deploy/docker/coolify.yml config --quiet
```
