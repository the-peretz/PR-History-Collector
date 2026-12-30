# Archive performance

## PR lookup and counts

Each collector write publishes the four-digit year in
`_index/archive/org=<owner>/repo=<name>/<number>.json`. Readers build the record
key from the authorized repository, year and requested number. Missing or invalid
years and missing target objects trigger one shared listing of the repository's
canonical `prs/` keys per request. A mismatched record number fails the request.
Similar results keep search order and skip missing records. Five indexed hits
take ten object reads with static scope. Shared registry checks add reads.

Under the repository lease, the first write of each collection lists canonical
keys once to seed a set of unique PR numbers. Each write marks `count.json` in
the same index directory as `null`, writes the record and year, then publishes
the set size. Duplicate numbers count once across years. During interruption or
on legacy stores, missing or invalid counts trigger a read-only listing. The
next successful collection write repairs the count. Readers never write indexes.

Before importing, deleting or restoring records outside the collector, pause
collection and remove the affected repository's derived archive directory.
Recollect the affected PRs to restore fast lookups. Until then the canonical
records remain readable. Deploy S3 grants before upgrading readers. Workers
need list access and index writes, MCP needs archive index reads and the portal
needs only count reads in this directory.

## Portal run reports

Each portal app keeps one temporary SQLite index for the storage configuration
and full configured repository list. The first report request lists `_runs/`
once and streams valid records into the index. It includes a run only when
every repository in it is in scope. Only display fields enter SQLite. The same
pass computes cost groups and the latest collection and mining status per
repository, including local job outcomes.

`GET /api/stored-runs?limit=100&offset=0` returns an array ordered by UTC start
time and then run ID, both descending. Missing timestamps sort last. The limit
is 1–500 and the offset counts rows from zero. A refresh between pages can
shift offsets. Within a snapshot, page requests, cost reports and repository
details make zero additional run object reads or listings. Counts and rules
are queried separately. Individual run details still read the source object.

A request rebuilds the index after 60 seconds, or 5 seconds when a job was
running at build time. A stored record marked `running` also shortens the
expiry, but only if it started within the last 65 minutes. Older records and
records without a valid start time do not, so a command run directly for longer
is refreshed every 60 seconds after that. Changes to storage configuration,
scope, the latest portal job ID or status, or local run directory metadata
trigger an earlier rebuild. External S3 changes and in-place file edits can
take until expiry to appear.

A rebuild lists `_runs/` again and reads only new records and records still
marked `running`. Others are copied from the previous index, so deletions are
reflected but edits to a finished record, such as a corrected cost, appear only
after a restart or a change of storage configuration or scope. Requests share a
lock during a rebuild. A storage error returns 503 and the next request retries
without exposing partial results. A `RUN_ID` you supply must be unique per run,
because a finished record that is overwritten is not read again.

SQLite uses a 2 MiB page cache target and can spill summaries to temporary disk.
Allow space for both the previous and replacement index during a rebuild.
The portal closes temporary databases on replacement and shutdown. Restarting
the app forces a fresh scan on the next report request.
