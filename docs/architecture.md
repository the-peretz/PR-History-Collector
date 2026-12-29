# Architecture

The CLI, local portal worker and Kubernetes Jobs use the same collection commands. The portal stores users, settings, repository selections and job status in SQLite. It keeps history in a separate store. The CLI has its own environment and can run without the portal.

## Data flow

Collection needs a GitHub App and storage. You can read the archive without an index, a model or an MCP server.

```mermaid
flowchart TD
    App["GitHub App · read access"] --> Collector["Collector and redaction"]
    Collector --> History["PR history · filesystem or S3"]
    History --> Miner["Optional AI rule mining"]
    Miner --> Candidate["Candidate rules and PR evidence"]
    Candidate --> Approval["Human review and approval"]
    Approval --> Rules["Approved rules"]
    History --> Index["Optional search index"]
    History -->|PR records| MCP["Read-only MCP · token and repository scope"]
    Index -->|Search results| MCP
    Rules -->|Verified hash| MCP
    MCP --> Client["Authorized clients"]
    MCP --> Advisor["Optional Actions advisor"]
    Advisor --> Comment["PR comment"]
```

Approval controls which rules MCP can serve. A client with repository access can still read the underlying PR records. The advisor uses its own GitHub permissions to post a comment.

## What survives a restart

- [Collection](../src/collector) reads through a GitHub App, applies pattern-based redaction and writes per-PR JSON, Markdown and metadata. A checkpoint tracks progress. Retrying can replace the same records. Updates across files can be interrupted. Large patches and nested review threads may be incomplete.
- [Indexing](../src/knowledge_base) uses saved documents. PostgreSQL tracks a model configuration. Managed ingestion syncs a whole S3 data source. See [recovery semantics](providers.md#index-and-search-pr-history).
- [Mining](../src/rules_miner) proposes rules with PR evidence. A human reviews the candidate and approves its hash. Protect the evidence, rules and approval records together. A new candidate needs new approval.
- [Portal](../src/portal) run status can diverge from worker progress after a crash. Inspect [worker recovery](development/portal-api.md#local-worker-recovery) before resubmission.

## Who can read the data

Portal readers share access to configured repositories. Administrators can also change settings, run jobs and approve guidance. [MCP](../src/mcp_server) has a separate bearer token and repository list. Every holder can read all listed repositories. By default, removing a repository from the portal leaves its data and MCP configuration intact. With the [shared registry](development/portal-api.md#sharing-active-repositories), MCP follows the active repository list.

The [advisor](../src/review_advisor) posts approved guidance where PR readers can see it. Optional model review sends patch content beyond GitHub. Review [data flows and limits](providers.md#optional-ai-review-of-changed-lines) before enabling it. Use separate deployments for groups with different access rights.
