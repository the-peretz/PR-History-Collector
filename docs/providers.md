# Providers and CLI reference

Start with [a local collection](getting-started.md). For the additional commands below, run `uv sync --locked --all-extras --python 3.12` and `. .venv/bin/activate` from the checkout root. Export the required variables from [the settings reference](../.env.example) in the same shell.

- [Storage and ingestion](#storage-and-ingestion)
- [Models and budgets](#reading-history-and-choosing-models)
- [Rules and evidence](#mine-and-approve-review-rules)
- [Indexing and search](#index-and-search-pr-history)
- [MCP server](#read-only-mcp-server)
- [GitHub Actions advisor](#optional-pr-review-advisor)

## Storage and ingestion

| STORAGE_PROVIDER | INGESTION_PROVIDER | Settings |
| --- | --- | --- |
| `filesystem` (default) | `none` (default) | Optional `DATA_DIR`, default `./data` |
| `s3` | `none` | Dedicated `S3_BUCKET` and optional `S3_ENDPOINT_URL` |
| `s3` | `bedrock` | AWS `S3_BUCKET`, `KB_ID` and `KB_DATA_SOURCE_ID` |

Unset unused settings, including `DATA_DIR` for S3 and both KB IDs for
collection alone. **Legacy deployments can incur ingestion charges.** Supplying
the bucket and both KB IDs without selectors, data directory or custom endpoint
retains managed AWS ingestion. Only managed jobs can omit `REPOS` to load active
repositories from `_config/repos.json`.

For S3, use the SDK credential chain and `AWS_REGION` (default `us-east-1`).
Grant object reads and writes, bucket listing to distinguish missing keys,
and delete access for lock objects. Compatible stores must support conditional
writes and deletes with ETags. Use only a trusted HTTPS origin for a custom
endpoint, with HTTP allowed on localhost, 127.0.0.1 or [::1] for development.
Use dedicated credentials. The CLI ignores SDK endpoint overrides from AWS
profiles, `AWS_ENDPOINT_URL` and service-specific environment variables.
Set `S3_ENDPOINT_URL` explicitly for a compatible store.
**Keep collection-only buckets separate from Bedrock
data sources.** Their writes bypass embedding cost tracking.

Managed jobs also need CloudWatch metric publishing and Bedrock ingestion
permissions. They retain a global collector lock and shared spend guard.
`SPEND_LIMIT_USD` defaults to 250 and applies only to estimated embedding cost.
It cannot cap the AWS bill.

## Output and recovery

Both stores use the same keys. For pull request 7 merged in 2026, expect

```text
prs/org=example/repo=widgets/year=2026/7.json
kb/org=example/repo=widgets/year=2026/7.md
kb/org=example/repo=widgets/year=2026/7.md.metadata.json
_checkpoints/example/widgets.json
_checkpoints/_collector/example/widgets.lock
_runs/<run-id>.json
```

Collection-only runs process repositories sequentially, print a JSON summary
to stdout and exit nonzero on failure or a busy repository. Rerun with the
same store to retry. A checkpoint tracks the update watermark and a page cursor
for each mode, so a collection and a full backfill each resume only their own
interrupted run. A cursor saved by an earlier version is ignored and that walk
starts again from the first page. A resumed collection that finds nothing left to
read past its cursor starts over from the first page in the same run. Otherwise a
resumed collection reads only below its cursor, so newer merges may wait for the
next run.

A resumed backfill reads the rest of the list, then returns to the first page and
reads down to the newest update it had seen before the interruption, regardless
of the history window. This picks up PRs merged or updated in the meantime, and
saves some PRs again. The backfill counts as complete only after that catch-up,
which can also be interrupted and resumed. A backfill that completes drops any
unfinished collection cursor. A backfill with a failed PR starts from the first
page next time.

The checkpoint also records where the history window started. Raising
`SINCE_MONTHS` makes the next collection ignore the watermark and read the whole
wider window again, including PRs already saved, which costs GitHub requests and,
with managed ingestion, counts them toward the embedding spend estimate again. A
checkpoint from an earlier version has no window start, so its watermark is
trusted and the current window is recorded on the next successful run. If you
widened the window before upgrading, run one full backfill to get the older PRs.

A collection can also move the recorded start later: when it leaves out a PR at
or above the watermark that the recorded window includes but the current one does
not. A later request for an older start then reads that window again. This
happens when an old PR gets new activity after it slides out of the window,
including after a full backfill. Daily runs with an unchanged `SINCE_MONTHS` do
not rescan.

Repeated PRs replace the same keys. Individual writes can succeed before an
interruption, so a partial set of objects or a stale running status can remain.
Local lock files persist after release. Portal and scheduled jobs release the
S3 lease when they finish, reach their time limit or receive a stop signal. The
lease can remain for 25 hours if the process is killed outright, for example
when it runs out of memory, if cleanup does not finish, or if a `rules-miner` or
`pr-index` command run directly is stopped with SIGTERM. Avoid overlapping long
jobs beyond that lease. Large diffs may use
partial file patches or be marked unavailable. Nested GitHub lists such as
reviews and comments have query limits.

When file patches are missing because GitHub refused a later page or the page
limit was reached, the record's `truncated` list includes `diff`. Temporary
errors leave the pull request for a later run.

## Handling repository content

Redaction is best effort. Pattern matching can miss secrets and remove harmless
text. Treat stored records and indexed documents as sensitive and restrict
read and query access according to repository permissions.

CI fix comments now use the generic prefix `<!-- ci-fix v` within the first 200
characters after leading whitespace. Update comment producers that use older
markers. Anyone can supply the prefix, so it does not authenticate the author.

## Reading history and choosing models

History readers use the collector's storage settings and require a comma-separated
`REPOS` allowlist of `owner/name` entries, case insensitive. Use plain names
here even if you configured collection with GitHub URLs. Readers need no GitHub
credentials. Grant S3 readers list access for the allowed prefixes and read
access for the corresponding records.

Generation and embedding are independent and disabled by default. Set
`AI_PROVIDER` with `AI_MODEL`, or `EMBEDDING_PROVIDER` with `EMBEDDING_MODEL`.
Choose a provider authorized to receive the repository content.

- `gateway` uses an explicit [OpenAI-compatible LLM gateway](#llm-gateway-and-bedrock)
  with a dedicated URL and credential. There is no fallback endpoint.
- `openai` uses `OPENAI_API_KEY` and `OPENAI_BASE_URL` (default
  `https://api.openai.com/v1`). A custom endpoint receives the key.
  Generation limits output with `max_completion_tokens`. If your
  OpenAI-compatible server only knows `max_tokens`, use `gateway` instead.
- `ollama` uses its OpenAI-compatible API at `OLLAMA_BASE_URL` (default
  `http://127.0.0.1:11434/v1`). HTTP is allowed only on loopback for either API.
- `bedrock` uses AWS credentials and `AWS_REGION` for Converse or Titan text
  embeddings. Provide the corresponding model ID for each enabled operation.
- `none` disables the operation.

Except for loopback Ollama, set positive decimal prices in USD per million
tokens and a budget in USD for each enabled operation. Generation uses
`AI_INPUT_USD_PER_MILLION`, `AI_OUTPUT_USD_PER_MILLION` and `AI_BUDGET_USD`.
Embedding uses `EMBEDDING_INPUT_USD_PER_MILLION` and `EMBEDDING_BUDGET_USD`.

Create one adapter per operation per invocation and reuse it for all calls.
The in-memory balance is shared by concurrent calls on that adapter. New
adapters and separate processes start fresh. Each request reserves one input
token per UTF-8 byte plus 128 for framing and the requested output maximum.
Reported usage settles the charge. An uncertain response or overrun stops
further paid calls on that adapter. Model requests have no automatic retries.
Prices and framing estimates can differ from actual charges. Use provider
controls for account-wide limits.

Mining and evaluation wait up to `AI_TIMEOUT_SECONDS` for each model reply,
a whole number from 1 to 3600 with a default of 600. AI review and embedding
requests always use 60 seconds. A request that times out may still be billed.
Portal and scheduled cluster jobs stop within one hour in total, whatever this
setting says.

Replies are not streamed, so model connections send TCP keepalive probes after
45 idle seconds; AWS NAT gateways, interface endpoints and load balancers drop
connections idle for 350. For Bedrock this needs a botocore release with
`tcp_keepalive_idle`. With an older one the operating system sets the idle
time, and waits over 350 seconds on AWS networks need
`net.ipv4.tcp_keepalive_time` below 350, for example 45.

### LLM gateway and Bedrock

Choose the two providers independently. `AI_PROVIDER` controls rule extraction,
consolidation, holdout evaluation and optional model review. With
`VECTOR_PROVIDER=pgvector`, `EMBEDDING_PROVIDER` controls document and query
vectors. With `VECTOR_PROVIDER=bedrock`, the managed Knowledge Base handles
embeddings internally. Changing `EMBEDDING_PROVIDER` cannot redirect that service.

For a gateway, configure the operator environment or Compose `.env` with
your own model aliases. Supply `GATEWAY_API_KEY` through a private environment
or secret, and set the rates and budgets described above before running a job.

```dotenv
GATEWAY_BASE_URL=https://gateway.example.org/v1
AI_PROVIDER=gateway
AI_MODEL=team/review
VECTOR_PROVIDER=pgvector
EMBEDDING_PROVIDER=gateway
EMBEDDING_MODEL=team/embeddings
EMBEDDING_DIMENSIONS=1024
```

The base URL must include the gateway's API prefix. The client appends
`/chat/completions` or `/embeddings` and uses bearer authentication.
Chat requests limit output with `max_tokens`, so a gateway that forwards to
an OpenAI reasoning model must translate it to `max_completion_tokens`.
Use HTTPS outside loopback. The gateway must return OpenAI-compatible
responses with token usage and a completed chat response. Use a stable
embedding model alias and its actual dimensions. Configure [PostgreSQL](#postgresql)
and `PGVECTOR_DSN` for vector search. Rebuild the index when changing
embedding models, endpoints or providers.

In the portal, the operator supplies the URL and key before startup.
Choose **gateway** under **Providers** for either or both operations.
The portal accepts a mounted `GATEWAY_API_KEY_FILE`. Restart after changing
the URL. Standalone commands read exported environment variables directly.

To mine via Bedrock while keeping gateway embeddings, change only
`AI_PROVIDER=bedrock` and `AI_MODEL` to a Converse-compatible model ID
or inference profile ARN. Set `AWS_REGION`, grant the calling identity
model invocation access and adjust generation rates. For the reverse setup,
keep gateway mining and use `EMBEDDING_PROVIDER=bedrock` with a Titan
text embedding model ID such as `amazon.titan-embed-text-v2:0`. Match
`EMBEDDING_DIMENSIONS` to the model's default output size and configure
its own rates. Bedrock uses the AWS SDK credential chain. The Compose
stack does not forward host AWS credentials automatically.

For a connection check, a portal administrator can use **Providers**.
The [checks](development/portal-api.md#interpreting-results) use the portal
identity and list models without sending repository content. For Bedrock in
Compose, explicitly supply `AWS_REGION` and an authorized identity through
a private deployment override. A gateway that implements inference without
`GET /models` can still work even if this check fails.

### Mine and approve review rules

Configure history access and opt in to generation above. Mining sends bounded
review text, inline diff context, titles and marked CI fixes to the selected
model. It excludes bot reviews and author replies. Review the evidence yourself
before approving. Records store whether GitHub reports each author as a bot.
Records saved by earlier versions lack this and only a few bot logins are
recognized in them. Run a backfill to add the author type. A model can cite a real PR and still misunderstand it.

```sh
rules-miner mine --repo example/widgets
# Read rules/org=example/repo=widgets/rules.md in the configured store.
rules-miner approve --repo example/widgets --hash "$REVIEWED_HASH"
rules-miner-eval --repo example/widgets --cutoff 2025-01-01
rules-miner retry --repo example/widgets
```

Set `REVIEWED_HASH` to the full SHA-256 value from the reviewed Markdown.
Approval requires no AI. It checks the Markdown against `rules.json` and
binds approval to repository, generation timestamp and rules, including PR
evidence. Readers verify the immutable Markdown in `reviews/<hash>.md`
selected by `rules.json`. If a crash leaves `rules.md` ahead of the current
JSON, the previous approval remains usable. Run retry before approving.
A successful new candidate needs fresh approval. Restrict writes to
the rules directory and repository leases to trusted operators. Anyone with
write access to both rules and approval records could forge approval.

The default `MINER_BATCH_SIZE` is 20 PRs (range 1–20). Set
`CONSOLIDATE_RULES=false` to skip model-assisted grouping. `MIN_SUPPORT`
defaults to three distinct PRs. When no request reaches that support, the
repository is completed and the run succeeds with zero rules and a null
`rules_hash`. No candidate is written, so an earlier candidate and its
approval stay as they are. A repository with no saved PR records fails
instead, so collect it first. Invalid evidence, failed model calls and budget
exhaustion also leave previous candidates intact. Mining and approval use the
same repository lease as collection.

Each batch's checked answer is saved under the repository's `asks/` folder,
beside its candidate. A later `mine` or `retry` sends only batches that are
new or changed, so a job that stops at a time or budget limit continues where
it left off, and a rerun after success pays for new work only. Consolidation is
a single request and is sent again on every run, so the candidate's wording can
differ between runs. A batch is matched by a SHA-256 of the provider, model,
endpoint setting and exact prompt. Changing the model or endpoint starts fresh,
as does changing `MINER_BATCH_SIZE` or upgrading to a release with a different
prompt. Batches follow PR number order. New higher numbers leave earlier
batches alone, but a lower number that arrives later, such as a long-open PR
merging or a backfill, changes every batch from that point on. A changed review
affects its own batch. Saved files hold redacted rule text and PR numbers, not
prompts or credentials. Invalid entries are requested again. You can delete the
folder to force fresh requests; old entries are not removed automatically. The
miner needs read and write access to it. Without that access it warns, mines
anyway and saves nothing.

Without `--repo`, mine and retry process the allowlist in order. A repository
that fails or is busy is reported, the others are still mined, and the command
exits with an error at the end. A failed model call closes the invocation
budget, and an exhausted budget cannot pay for more requests. In both cases
the command stops there and leaves later repositories for retry.
Each repository has a `state.json` beside its candidate.
Mine schedules all selected repositories before the first model call.
Retry processes pending, failed or interrupted (running) repositories from saved PRs with
current settings and a fresh invocation budget. It skips completed and
unstarted repositories. No GitHub access is needed.

Evaluation mines in memory from PRs dated before the cutoff and reports the
fraction of later human review bodies and inline comments the model judges
covered. It uses merge date or, for unmerged PRs, creation date. It writes
nothing to the store and does not use saved batches.

### Index and search PR history

`VECTOR_PROVIDER=none` disables semantic search by default. Both search
backends require `REPOS` and the corresponding storage settings. Treat
results as untrusted PR excerpts. Redaction is best effort. Restrict access
to the index as you would the source records.

#### PostgreSQL

Use a dedicated database with pgvector installed on the server. Configure
an embedding model and its budget as described above. Set the dimensions
to the actual model output size. This example assumes an existing local
Ollama model with 768 dimensions and a database named `pr_history`.

```sh
uv sync --extra pgvector
. .venv/bin/activate
export VECTOR_PROVIDER=pgvector PGVECTOR_DSN=postgresql://localhost/pr_history
export EMBEDDING_PROVIDER=ollama EMBEDDING_MODEL=nomic-embed-text EMBEDDING_DIMENSIONS=768
pr-index --init
pr-index --repo example/widgets
pr-index --retry
```

Initialization creates the vector extension and tables. Have the database
administrator provision the extension first if needed. The index binds to
the provider, model, endpoint setting or AWS region, and dimension count.
To switch configurations, initialize a fresh database and reindex. Use a
read-only database role for search.

Run `pr-index` after collection to update all repositories in `REPOS`.
The command schedules work under `_index/owner/name.json` and holds the
repository lease during each scan. It embeds redacted Markdown in chunks
of up to 2,000 characters, omits raw diffs, skips unchanged documents and
replaces each changed PR in one transaction. Removing a source file does
not purge the corresponding index rows. Rebuild into a fresh database
after deletions. On failure, `--retry` resumes pending and failed repositories
from saved records with a new invocation budget. No GitHub access is needed.

To exercise the real database test, set `PGVECTOR_TEST_DSN` to an **empty
disposable database** with pgvector available. Run
`uv run --extra pgvector pytest -q tests/integration/test_pgvector.py`.
The test creates tables and a failure constraint and leaves them in place.
Discard the database afterward.

#### Bedrock Knowledge Bases

Set `VECTOR_PROVIDER=bedrock`, `STORAGE_PROVIDER=s3` and
`INGESTION_PROVIDER=bedrock`. Supply `S3_BUCKET`, `KB_ID` and
`KB_DATA_SOURCE_ID` and use the collector's managed ingestion path.
Scope the data source to `kb/`. Bedrock manages embeddings and may charge
for retrieval. Queries filter on both organization and repository. Each
query makes one Retrieve call for up to 100 chunks, whatever the hit limit,
so responses are larger than the hits returned. Each chunk received must
match the collector's S3 document location and metadata.

Managed ingestion synchronizes the **entire data source**. Dedicate one
bucket and data source to the same set of repositories. Set `REPOS` to
cover all repositories collected there. Bedrock cannot limit a sync to
`--repo`. Allow `bedrock:GetIngestionJob` and `bedrock:StartIngestionJob`
and read/write access to the collector checkpoints and lock.

* `pr-index --status` (also plain `pr-index`) checks the saved job once
  and records its outcome without starting a job. No GitHub credentials
  are needed. A job that reports failed documents counts as failed.
* `pr-index --retry` checks first, then starts a sync for failed or
  stopped jobs or pending work within `SPEND_LIMIT_USD`. Retries may incur
  charges. The guard includes the previous failed job estimate and new
  writes. A running job or an unknown job status blocks a new dispatch.
  If the original start response was lost, retry reuses the saved client
  token. Check the status again later to confirm completion.

Both commands take the collector lock. The collector saves a pending cost
estimate before each document write. Interrupted writes can therefore
overestimate pending spend. If recovery encounters an unexpected balance,
it stops and preserves both checkpoints. The collector records its request
before dispatch and saves the job ID in `_checkpoints/_ingestion.json`
before clearing the submitted tokens from `_checkpoints/_spend_state.json`.
Later writes remain queued. Keep both objects across restarts. A failed
or ambiguous submission needs explicit retry.

#### Search in Python

```python
from core.history import History
from knowledge_base import search_from_env

lookup = search_from_env(History.from_env())
hits = lookup("example/widgets", "retry handling", top_k=5)
```

Reuse the callable for the lifetime of a server to share one embedding
budget. For a single call use `knowledge_base.search(history, repo, query,
top_k)`. Queries accept up to 4,096 characters and 1–20 hits. Each hit
contains `repo`, `pr_number`, `text` and `score`. Each PR appears once,
with the text and score of its best-matching chunk. pgvector applies the hit
limit to PRs. Bedrock returns the distinct PRs among its top 100 chunks, so
it can return fewer hits than requested even when more PRs match.

## Read-only MCP server

Configure storage and set `REPOS` to a comma-separated list of allowed `owner/name` pairs.
Every holder of the bearer token has read access to **all** those repositories.
Generate a fresh token and pass it to your client through a secret store.

```sh
export MCP_BEARER_TOKEN="$(openssl rand -hex 32)"
uv run --extra mcp mcp-server
```

Connect with streamable HTTP at `http://127.0.0.1:8000/mcp`. Send
`Authorization: Bearer <token>` on every request and accept both `application/json`
and `text/event-stream`. The server returns stateless JSON responses. Set
`MCP_HOST` and `MCP_PORT` to change the listener. Keep it on loopback or put it
behind a trusted TLS proxy with restricted network access. Authenticated
`GET /health` returns `{"status":"ok"}` to check the server process. It does
not access history or call a provider.

- `list_repos()` lists allowed repositories. Except for history search, other tools require `repo` as
  `owner/name` or a unique short name, case-insensitive.
- `get_pr_record(repo, pr_number)` summarizes bot activity and omits diffs by
  default. Set `include_bot_reviews=true` for bot text. Set `include_diff=true`
  and pass each `next_diff_offset` as `diff_offset` until null. Pages contain
  at most 30,000 diff characters. Text bodies are shortened after 2,000 characters.
- `get_repo_rules(repo)` returns verified approved rules or `status=not_approved`.
- `search_pr_history(query, repo, top_k=5)` returns up to ten excerpts, one per PR.
  Omit `repo` to search all currently authorized repositories, with one
  vector query per repository. Above 20 repositories, specify one explicitly.
  Global search ranks by descending score, then repository and PR number,
  retaining the best excerpt per repository and PR. The same ten-result and
  response size limits apply across the entire search. A provider failure or
  scope change during global search invalidates the result.
  `get_similar_prs(title, files_changed, repo)` returns up to five summaries.
  Only these two tools require a vector provider. Add `--extra pgvector` when using PostgreSQL.

Tool data is capped at 40,000 JSON characters. Check `truncated=true` on the
object or final list item before relying on a result. Treat PR text as untrusted input.

## Optional PR review advisor

The reusable workflow posts a nonblocking GitHub.com checklist of up to five
approved rules with links to historical PRs. It ranks rules by shared words
with the current PR title, keeping the miner's order on ties. By default it
sends only the repository name to MCP and reads no patches or model output.
The workflow never checks out or runs PR code. The comment is visible to everyone who can read the PR, so
review the guidance and its evidence for that audience before approval.

1. Allow the exact repository in `REPOS`, approve any rules and expose the server
   to the runner at a trusted HTTPS URL ending in `/mcp` without redirects.
   Use a dedicated server scoped to this repository to limit token access.
2. Configure the caller repository variable `MCP_URL` and Actions secret
   `MCP_BEARER_TOKEN`. Protect changes to workflows and the endpoint setting.
3. Copy `.github/workflows/pr-review-advisor.yml` to the same path on the
   caller's trusted default branch. Add the following separate caller workflow.
   Keep this privileged `pull_request_target` job isolated from PR code and
   artifacts. Leave it out of required status checks.

```yaml
name: Review checklist
on:
  pull_request_target:
    types: [opened, reopened, synchronize, edited, ready_for_review]
permissions:
  pull-requests: write
jobs:
  checklist:
    if: github.event.pull_request.head.repo.full_name == github.repository
    uses: ./.github/workflows/pr-review-advisor.yml
    secrets:
      MCP_BEARER_TOKEN: ${{ secrets.MCP_BEARER_TOKEN }}
```

For a private endpoint, set `with.runner` in the caller job to the label of
a trusted isolated Linux runner with Python 3.9+ and access to MCP. The
default is `ubuntu-latest`. Keep the label fixed in the trusted workflow.

The job skips forks and Dependabot actors. Runs are serialized per PR.
The advisor checks the open PR head and rechecks approval before writing.
It updates only the first marked GitHub Actions bot comment and skips
identical content. A confirmed loss of approval replaces an existing
checklist with a notice. Changes take effect on the next run. If the server
is unreachable, rules are truncated, approval changes mid-run or the
comment search cannot establish absence within five pages of 100, the
advisor leaves existing comments alone. Use the displayed commit and
rules hash to identify older snapshots. Check the Actions warnings and job
summary when a lookup fails or the advisor falls back after an AI error.
The advisor omits raw error messages to protect credentials and PR content.

The `review-advisor` entry point expects the Actions event and environment.
The workflow embeds the same standard-library Python source from
`src/review_advisor/advisor.py` so it needs no release or checkout. Keep the
indented copy in sync when editing it. A unit test compares the two.

### Optional links to similar PRs

Set the caller's Actions repository variable `ENABLE_SIMILAR_PRS=true` and
configure a vector provider and populated index on the MCP server. This works
independently of AI review. The runner fetches the first ten changed file
entries from GitHub and sends the PR title and filenames up to 256 characters
each to `get_similar_prs` over HTTPS. The MCP server applies best-effort
redaction before search. Enable this only where the server and search
provider may receive these data. This option alone sends no patches to MCP.

The comment links up to three distinct other PRs from this repository.
It omits their titles, excerpts and reviewer text. Without approved rules
the comment reports that guidance is unavailable and can still show related
PRs. Only approved rules can produce recommendations. If search fails the
advisor omits the section and can retry on the next event.

The comment caches successful searches, including empty results, by repository,
PR number, head, base and title. Delete the comment to refresh after reindexing.
When both options are enabled a fresh review can incur two searches, one for
the links and one for the generation context.

### Optional AI review of changed lines

1. Configure the MCP server's generation provider, model and applicable budget
   settings described above. Set `ENABLE_AI_REVIEW=true` on that server and
   restart it. With a generator configured, approved rule responses advertise
   `ai_review=true`. Every authorized client can then call
   `review_changes(repo, rules_hash, files)` and consume the shared generation
   budget for that server process. Restrict access accordingly.
2. Set the caller's Actions repository variable `ENABLE_AI_REVIEW` to `true`.
   The workflow requires both AI opt-ins before sending patches. Remove the
   variable to resume title matching alone.

In the default AI mode, the runner sends **raw filenames and patches** over authenticated HTTPS to
your MCP server. It considers only the first ten GitHub API file entries,
skipping missing patches, files without additions, paths over 256 characters
and patches that exceed the remaining 24,000-character total. The server
checks repository scope and the current approval hash. It applies best-effort
secret redaction before sending selected patches, filenames and up to 50
approved rules to the generation provider. If vector search is enabled,
redacted filenames also go to search and up to three similar PR titles from
the same repository go to generation. Redaction can miss secrets. Enable this
only where all those services may receive repository code and history.

The model has no tools. It returns up to five triples of zero-based rule and
file indices and a one-based added line number. The server and workflow both
check these references. Only approved guidance, historical evidence links
and links to changed lines appear as suggestions in the same bot comment.
Treat them as leads for human review. Untrusted patches can influence the
model, GitHub can omit or truncate patches, and a valid line reference cannot
establish a violation. Empty results, invalid responses and review failures
fall back to title matching when guidance remains available and current.

After a successful review the bot stores the head SHA, base SHA, approved
rules hash, review mode and coverage notices with validated rule indices,
file digests and line numbers in a hidden comment marker. Upgrading to
the v3 marker or changing mode triggers a fresh review once. Events with the same snapshot reuse
the result without calling the generation model again, even when
there were no findings. Title edits can still reorder an empty review's
checklist. A model outage therefore leaves current findings intact. Changing
either commit or the guidance hash triggers a new review on the next event.
If that attempt fails, the fallback checklist has no review marker so later
events can retry. Deleting the comment also removes the cached result.

### Expanded AI review

After enabling AI review on both sides, set the caller repository variable
`ENABLE_EXPANDED_REVIEW=true`. The workflow reads up to four pages of ten
files. It makes at most four sequential review calls, each limited to ten
patches or fragments, 24,000 patch characters and 256 output tokens. Each
call can also incur one vector search. Separate similar PR links can add one
more search. The workflow timeout is ten minutes.

Oversized patches contribute contiguous added lines with their original
line numbers. These fragments omit surrounding context. The workflow skips
oversized individual lines and oversized patches with private key markers.
The comment and job summary report detected truncation, missing patches
and failed requests. Valid findings from successful batches survive a
partial failure. At most five distinct rules appear. Failed requests prevent
caching, so the next event can repeat the entire review and its costs.

The runner sends up to ten **raw commit subjects** to MCP, skipping subjects
over 2,048 characters. The optional `commits` argument to `review_changes`
enables this context for any authorized AI client. MCP redacts each subject
before limiting it to 200 characters for generation. With vector search,
the model also receives a redacted human review or thread excerpt of up to
300 characters per similar PR from the same repository, up to three per
batch. Treat this context as untrusted and enable AI access only where
these data can be shared. Only approved rules can produce findings.
