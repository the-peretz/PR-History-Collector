# Migrating an existing deployment

1. Pause schedules and wait for all writers and managed ingestion to finish. Record the old image, settings and storage locations. Back up portal state while stopped, history including checkpoints and approvals, and any database. Test restoration in isolation.
2. Select [storage and ingestion](providers.md#storage-and-ingestion) explicitly. A legacy bucket plus both KB IDs can enable paid ingestion automatically. For collection alone use a separate destination, set `INGESTION_PROVIDER=none` and remove both KB IDs. Set compatible-store endpoints via `S3_ENDPOINT_URL`.
3. Preserve relative [object keys](providers.md#output-and-recovery) and the matching checkpoints for the same source. Keep both managed spend and ingestion checkpoints together. Avoid reusing managed job state for a different data source. For a new source, plan a fresh collection and review indexing costs.
4. Configure portal repositories separately from CLI and MCP `REPOS`. Portal backfills leave the legacy S3 registry unchanged. Update CI fix producers to the [current prefix](providers.md#handling-repository-content). Import legacy rules separately using the review procedure below.
5. Test one repository before resuming schedules. Compare known PR numbers, Markdown, checkpoint progress and reader permissions. If the embedding model, endpoint or dimensions changed, initialize a fresh pgvector database and reindex. Removing source records also requires a rebuild to remove stale hits.

If checks fail, stop the new writers, reconcile any dispatched remote jobs and restore the matching old version, configuration and snapshots together. Restoring local files cannot cancel external work or reverse charges.

## Checkpoints from earlier versions

Existing checkpoints keep their watermark, so upgrading does not trigger a
rescan. A saved page cursor is ignored once, and that run starts from the first
page. Raising `SINCE_MONTHS` now collects the older PRs, but a checkpoint from an
earlier version does not record its window. If you raised it before upgrading,
run one full backfill (`FULL_BACKFILL=true`, or **Backfill** in the portal).
Because a backfill includes every merged PR, review its cost first.

## Upgrading an indexed archive

Apply the [S3 permissions and index recovery instructions](performance.md)
before switching readers or workers. Keep the canonical PRs and derived
index from the same snapshot. For partial restores or imports, invalidate
the affected archive index while writers are stopped. Restart the portal
to discard its temporary reporting database.

## Legacy CI comments and rules

During a producer transition set `LEGACY_CI_FIX_MARKER_PREFIX` on the collector
and miner to the literal old prefix, for example `<!-- old-build v`. Configure
this operator-only setting in the portal process environment, the Compose
environment or the Helm chart's `env` map. Workers also receive it for indexing.
Both prefixes match in the first 200 characters after leading whitespace. Comments
remain untrusted. Mining reads saved conversation comments directly. Existing
KB documents need regeneration and reindexing to reflect the additional marker.

Restore PR records first. Keep old rule files and approvals outside the target
rules directory. With the target store and `REPOS` configured, run

```sh
rules-miner import-legacy --repo example/widgets --file ./backup/rules.json
```

The local JSON must contain a matching `repo` (`example/widgets`) and a nonempty
`rules` array in canonical order. The importer checks rule text, categories,
IDs, support, confidence and distinct evidence PR numbers against the current
format. It verifies that each cited PR exists in the target repository.
Reviewers still need to check that the PRs substantiate the rules.

Import needs no model or GitHub calls. Remote stores can incur listing, read
and write charges. A successful import replaces the current candidate, ignores
legacy approval metadata and prints a fresh hash. Read
`rules/org=example/repo=widgets/rules.md`, then follow the
[approval procedure](providers.md#mine-and-approve-review-rules).
If publication is interrupted, rerun the import before approving.
Import leaves mining retry state unchanged. Review pending jobs before
resuming schedules, as a successful mine replaces the imported candidate.
