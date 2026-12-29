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
