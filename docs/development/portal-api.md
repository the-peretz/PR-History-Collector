# Private portal API

Run `uv run --frozen --extra portal portal-api` from the repository root.
`portal-web` starts the same service. Include `--extra pgvector` for Postgres
jobs. The service reads the process environment at startup. Use one process
per state directory. Defaults are `PORTAL_HOST=127.0.0.1`, `PORTAL_PORT=8080`
and `PORTAL_STATE_DIR=.portal`. Keep the state directory private, owned by
the service user and mode 0700. Back up its SQLite file `portal.db` while
the service is stopped. Store collected data separately.

## First login

Read `.portal/bootstrap.secret` locally. The generated file is mode 0600.
Alternatively supply a random `PORTAL_BOOTSTRAP_SECRET` of 16–512 characters.
Send it once to create the local administrator. Choose a username of 1–64
ASCII letters, digits, dots, hyphens or underscores and a 12–256 character
password. Bootstrap closes after success and removes the generated file.
Passwords use salted scrypt. Sessions expire after eight hours.

Use HTTP only on loopback. For remote access use a private TLS reverse proxy
with request size and sign-in rate limits. Set `PORTAL_ORIGIN` to its exact
HTTPS origin to enable Secure cookies. Cookies are HttpOnly and SameSite=Lax.
Keep request bodies and callback query strings out of proxy logs.

To enable OIDC alongside local login, configure `OIDC_ISSUER` (HTTPS),
`OIDC_CLIENT_ID`, `PORTAL_ORIGIN` and optionally `OIDC_CLIENT_SECRET` for
client_secret_post. Register the origin plus `/auth/callback` as the redirect
URI. The issuer must support discovery, authorization code with S256 PKCE,
and signed RS256 ID tokens with a key ID. Supply comma-separated exact
subject IDs without spaces in `OIDC_ADMIN_SUBJECTS` and `OIDC_READER_SUBJECTS`.
Unknown subjects are denied. Admin wins on overlap. Use `PORTAL_AUTH=oidc`
to disable local login and setup. The default is `local`.

## Google Workspace login

Enable this mode only if every account in one Workspace domain may read all
configured repositories. Register a web client with the callback URL
`https://history.example.org/auth/callback`. For example, set these variables
in the portal process or the environment used by Docker Compose.

```sh
export PORTAL_ORIGIN=https://history.example.org
export OIDC_ISSUER=https://accounts.google.com
export OIDC_CLIENT_ID=example.apps.googleusercontent.com
export OIDC_GOOGLE_WORKSPACE_DOMAIN=example.org
export OIDC_ADMIN_EMAILS=operator@example.org,backup@example.org
```

Supply `OIDC_CLIENT_SECRET` through the portal environment. A directly run
portal also supports `OIDC_CLIENT_SECRET_FILE`. Recreate the Compose portal
with `docker compose up -d --force-recreate portal`. Keep the loopback port
behind your private proxy. In Helm use the equivalent values below and put
`OIDC_CLIENT_SECRET` in the named Kubernetes Secret.

```yaml
portal:
  origin: https://history.example.org
  existingSecret: portal-login
  oidc:
    OIDC_ISSUER: https://accounts.google.com
    OIDC_CLIENT_ID: example.apps.googleusercontent.com
    OIDC_GOOGLE_WORKSPACE_DOMAIN: example.org
    OIDC_ADMIN_EMAILS: operator@example.org,backup@example.org
```

Choose **Sign in with OpenID Connect**. The portal requests `openid email`
and checks the signed ID token. Both the hosted domain (`hd`) and the verified
email domain must match the configured domain exactly, ignoring ASCII case.
Missing claims, subdomains and personal accounts fail. Only explicit email
matches receive admin access. All other matching accounts are readers.
An empty admin list grants no Workspace administrators. Subject allowlists
are ignored in this mode. Remove both Workspace settings to return to subject
allowlists. Sessions do not cross between modes.

A sign-in in progress is held in a signed cookie in that browser for five
minutes. Restarting the portal ends sign-ins in progress, so start again.

Test both roles before setting `PORTAL_AUTH=oidc` or Helm `portal.auth: oidc`.
Remove admins before reassigning their addresses and restart the portal to
apply role changes. Existing sessions check the configured role on each
request. Google membership is checked at sign-in and sessions can last eight
hours.

## Using the console

Open http://127.0.0.1:8080/ on the host, or visit your private HTTPS
origin. Enter the bootstrap secret and new credentials on first use.
Subsequent visits offer the configured sign-in methods. Use **Sign out**
before leaving a shared device.

1. In **Providers**, check which server credentials are present. Set the
   GitHub App ID, installation ID and history window, then save. Configure
   models, positive USD budgets and per-million token rates before running
   paid jobs. Refresh reloads saved values and discards unsaved edits.
2. **Add repository** accepts an owner/name. Enable mining if desired.
   Saving selects the default repository. You can check GitHub App access
   first, or request an immediate full backfill. A full backfill scans all
   merged pull requests and may increase embedding costs. Use **Repositories** to change
   that default, edit mining or remove access. The repository picker on
   **Overview** changes the target for that run only.
3. On **Overview**, choose the action and resolve any listed missing
   settings. For mining or retrying mining, type the repository name
   when prompted. Start the run, then expand its entry in **Runs** for timing
   and status. Active runs update automatically. After a connection error,
   refresh and check the run list before submitting again.
4. After mining, open **Rules**, choose a repository and check each
   recommendation against the listed pull requests. Choose **All repositories**
   for the full catalog or select **Approved only** to filter it. Approval applies to
   the entire displayed hash. If the candidate changed, refresh and review
   the replacement before approving.
5. Open **Help** for the operator handbook. Bookmark a chapter such as
   `/#help-recovery` or `/#help-health`. Readers can
   inspect repository and job data. Administrators can also use **Audit**
   to review recent portal changes and job requests.
6. On **Runs**, expand a stored record for token counts, timing and recorded
   estimates. The same job may have a portal entry and a stored record.
   **Costs** uses only stored records, including those from external jobs.

## HTTP contract

Use JSON and the same origin throughout. Send the session cookie and
`X-CSRF-Token` from the session's `csrf` field on authenticated writes.
Both roles can read configured repositories. Only admins can change
configuration, run jobs and approve rules. Errors return `{"detail":"…"}`.
Expect 401 for missing authentication, 403 for denied access, 404 for
unconfigured repositories, 409 for conflicts, 422 for invalid inputs
and 503 for storage failures.

| Request | Body and result |
| --- | --- |
| GET /healthz | Public, returns `{"ok":true}` |
| GET /api/session | Public, returns `{username, role, csrf, bootstrap, oidc, local}`. First three fields are null when signed out. The rest are booleans. Roles are `admin` and `reader`. |
| POST /api/bootstrap | `{username,password,secret}` returns the new session |
| POST /api/login | `{username,password}` returns the new session |
| POST /api/logout | No body. Invalidates the session and returns signed-out state |
| GET /auth/login | Redirects to the issuer. GET /auth/callback with code and state redirects to / on success |
| GET /api/repos | Array of `{repo:"owner/name",mine:false,selected:true,state:"active"}` |
| GET /api/repos?details=true | Adds unique `pr_count` from stored filenames, `rules` (none, candidate or approved) and latest `collection` and `mining` ({started_at,status} or null) from portal jobs and scoped run records |
| POST /api/registry/publish | Admin only. Retry publication from SQLite. Returns 503 on failure or 409 if disabled |
| POST /api/repos | Upserts and returns one repository. The example above shows flag defaults. Selecting one clears previous selection. Optional booleans `verify` and `backfill` default to false. A successful backfill request adds the initial `run` to the response |
| DELETE /api/repos/{owner}/{name} | Returns `{repo}`. Removes portal access. Stored history and in-flight jobs remain |
| GET /api/settings | `{values,choices,secrets,missing,storage,ingestion}`. Values are strings, choices map selectors to allowed strings, secrets map names to presence booleans, missing maps each action to an array of field names |
| PUT /api/settings | Partial flat object of string values. Returns updated settings |
| GET /api/runs | Latest 100 configured-repository runs, newest first |
| GET /api/runs/{id} | One portal job, limited to configured repositories |
| POST /api/runs | `{repo,action}` returns HTTP 202 and the initial run. Optional `confirm_repo` must match the canonical repository name if supplied |
| GET /api/stored-runs?offset=0&limit=100 | Skip `offset` records and return up to `limit` (1–500), newest first, with undated records last |
| GET /api/stored-runs/{run_id} | One scoped stored record by string ID |
| GET /api/audit | Admin only. Up to `limit` recent events with Unix time, actor, login source, action, repository and details |
| POST /api/probes/{provider} | Administrator with CSRF token. Use `gateway` or `bedrock` and no body. Returns `{message}` |
| GET /api/repos/{owner}/{name}/rules/export/{target}?rules_hash=HASH | Download approved guidance as `agents`, `claude` or `cursor`. A stale hash or missing approval returns 409 |
| GET /api/rules | Verified rule documents. Optional `repo=owner/name` and `approved_only=true` filters |
| GET /api/costs?breakdown=true | USD estimates grouped in `by_repo`, `by_month` (UTC), `by_kind` and `by_basis`, plus `total`, `estimated_usd` for managed embeddings and `unpriced_runs` |
| GET /api/costs | `{estimated_usd}` sums available managed embedding estimates from stored runs wholly within configured repositories. Null when unavailable. Excludes model calls and other charges |
| GET /api/repos/{owner}/{name}/rules | Empty object or `{repo,generated_at,rules_hash,approved,rules}`. Rules contain id, rule, category, confidence, support and evidence_prs. Render model text as plain text |
| POST /api/repos/{owner}/{name}/rules/approve | `{rules_hash}` requires the exact reviewed hash and returns `{"approved":true}` |

Both list endpoints supporting `limit` accept 1–500 and default to 100.
Stored records under `_runs/` must name at least one repository and all
must be configured. Responses include ID, repositories, action kind, status,
trigger, job name, timestamps, token counts, numeric counters and cost fields.
Raw errors and arbitrary extra fields are omitted. The first report scans records.
Pages, costs and repository details reuse the [temporary index](../performance.md)
for up to 60 seconds, or five seconds during active jobs. New arrivals may
shift page boundaries. Shared costs
are divided equally across distinct repositories. Missing estimates and
running jobs count as unpriced. Totals are null if no estimate is available.

The optional visibility check lists installation repositories and requires
the GitHub App private key on the portal server. A worker-only secret is
insufficient. A failed check prevents the save. If dispatch fails after
saving, refresh and start Backfill from Overview. Audit events remain in
the private SQLite database after repository removal. They include edited
setting names, without values, and approval hashes. CLI operations bypass
the portal audit log.

A portal run has `{id,repo,action,status,message,started,finished}`. IDs are integers.
Times are Unix seconds with null finish while running. Status is `running`,
`succeeded` or `failed`. The local service runs one job at a time with a
one-hour timeout, discards subprocess output and marks interrupted jobs
failed on startup. Inspect repository locks and checkpoints before retrying.
Retried mining reuses the batches it already
[saved](../providers.md#mine-and-approve-review-rules).
Actions are `collect`, `backfill`, `mine`, `retry-mine`, `init`, `index`
and `retry-index`. Mining requires the repository's mine flag. Initialization
sets up the shared pgvector schema. For Bedrock use the CLI for whole-source
index reconciliation. The injectable runner in `create_app(runner)` takes
`(action, repo, env)` and returns a success boolean.

## Provider settings

Editable fields follow [.env.example](../../.env.example). Only the keys in
`values` can be saved. They include GitHub App and installation IDs, history
window, AI and embedding provider selectors, model names, budgets, rates,
embedding dimensions and vector provider. Saved fields override environment
defaults immediately for future jobs. The portal maintains its own repository
list independently of CLI `REPOS`.

Operators control storage, ingestion, bucket, model endpoints, data paths
and AWS configuration through the environment. Restart to apply environment
changes. For `GITHUB_PRIVATE_KEY_PEM`, `OPENAI_API_KEY`, `GATEWAY_API_KEY`, `PGVECTOR_DSN`,
`PORTAL_BOOTSTRAP_SECRET` and `OIDC_CLIENT_SECRET`, use the named variable
or append `_FILE` to name a mounted file. Fixed file references take precedence.
Rotated provider files are read on the next job. Only submit nonsecret values
in editable fields. Checks report missing fields without contacting providers.

## Local worker recovery

Keep `worker.lock` in the state directory on a POSIX filesystem supporting
`flock`. The API reserves the lock before accepting a local run. The child
inherits it and sets its own 58-minute alarm. At that limit, or on SIGTERM, it
releases its repository lease and exits, with code 124 or 143. It has 60 seconds
for that cleanup before it is ended regardless. A job blocked where it cannot
handle the limit is ended after 59 minutes without cleanup and is reported as
failed. Scheduled and Kubernetes jobs do the same. Kubernetes jobs use a
`podFailurePolicy` to report the time limit. If the API crashes, a restarted
service records the interrupted run as failed because its outcome is unknown.
The child may still finish writes. New jobs receive HTTP 409 until it exits.
Never remove the lock file to clear a busy state.

Portal jobs set `COLLECTOR_STRICT_EXIT=1`. A managed collection skipped
because another collector holds the lock exits with code 20. Reaching the
embedding spend limit exits with code 21. Both produce failed portal runs
with distinct messages. Wait for the other collector or review the budget
before retrying. The standalone CLI keeps its original exit behavior by default.

## Whole-account charges

With `PORTAL_ACCOUNT_COSTS=true`, administrators can request `GET /api/account-costs?months=3` (1–12 months) from the Costs page or API. This uses AWS Cost Explorer with account-wide permissions. Results are cached for six hours per process and month range. Queries can incur charges. Set `PORTAL_COST_SERVICES` to a comma-separated service list to include additional billing labels beyond Amazon Bedrock. These monthly figures include other workloads and can lag behind current usage.

## Sharing active repositories

Existing repositories and new entries saved without backfill are active.
Adding a new repository with `backfill: true` saves it as `pending_backfill`.
Only that entry's successful backfill can activate it. A failed start, busy
worker, timeout or failure leaves it pending. Choose **Backfill** on
**Overview** to retry. Editing flags preserves state. Running a backfill
for an active repository leaves it active. Kubernetes completion is checked
on startup, on job requests and when reading repository details.

Set `SHARED_REGISTRY=true` on the portal, MCP server and scheduled workers
using the same history storage. The default is false. Run one portal process
as the only writer for each store. SQLite remains authoritative. Startup,
repository changes and activation replace `_config/active.json` with an
active-only snapshot such as
`{"version":1,"repos":[{"repo":"example/lib","mine":true}]}`.
Grant only the portal write access to this key. MCP and workers need read
access. Restrict filesystem writers to trusted workloads.

Schedule these commands in the installed environment with provider settings
and credentials supplied independently of portal settings.

```sh
SHARED_REGISTRY=true python -I -m portal.worker collector
SHARED_REGISTRY=true python -I -m portal.worker rules_miner mine
SHARED_REGISTRY=true python -I -m portal.worker rules_miner retry
```

For Helm set `sharedRegistry: true`. Collection and mining CronJobs can omit
`repo` to use all eligible entries. Set a single `repo` to narrow a job.
Index jobs still require a repository. Omit `mcp.repos` to follow all active
repositories or supply a comma-separated ceiling. For example, alongside
the normal image, credentials and provider values, use

```yaml
sharedRegistry: true
cronJobs:
  daily: {action: collect, schedule: "0 2 * * *"}
  weekly: {action: mine, schedule: "0 6 * * 1"}
```

MCP checks the snapshot on every lookup. Scheduled workers read it at
launch. Explicit `REPOS` limits either consumer to the intersection.
Mining and retry also require `mine: true`. An empty scope returns no
repositories and launches no work. A mining job continues past a repository
that fails, then exits with an error, unless the
[model budget stops it](../providers.md#mine-and-approve-review-rules).
A repository with no recurring feedback succeeds with zero rules and keeps
its earlier candidate and approval. Missing or invalid snapshots fail
closed. Changes take effect after publication and leave in-flight work
and archived history intact. Direct collector and miner CLIs retain their
existing configuration.

Check `GET /api/settings` for `registry` (disabled, published or stale).
If publication fails, SQLite retains the change and readers may still use
the last published snapshot, including removed repositories. Pause readers
and schedules for urgent revocations. Repair storage access, use **Retry
publication** in the console or restart the portal and verify MCP's
`list_repos` before resuming. Restore the authoritative database before
starting a replacement portal to avoid overwriting the snapshot.

## Interpreting results

Running collection and backfill rows in `GET /api/runs` may include
`progress` with `scanned`, `saved`, `total`, `elapsed` and `eta`. Times are in
seconds. The collector writes a snapshot after each page under
`_runs/progress/{job_name}.json`. Only fresh backfills can estimate remaining
time from the observed rate. Treat null as unknown and use the job status
to determine completion.

The connection checks use the portal process credentials. Gateway checks
require a successful GET to the configured base URL plus `/models`. Bedrock
checks require `AWS_REGION` and `bedrock:ListFoundationModels`. Listing may
be denied even if inference works. Neither check invokes a model or verifies
embedding dimensions. Kubernetes mode returns 409 because worker credentials
may differ.

Review the evidence before approving a rules hash. Even approved text can
contain unsafe instructions. Inspect the download, then merge selected lines
into your existing `AGENTS.md` or `CLAUDE.md`, or place a reviewed
`review.mdc` under `.cursor/rules/`. The server never edits your checkout.
