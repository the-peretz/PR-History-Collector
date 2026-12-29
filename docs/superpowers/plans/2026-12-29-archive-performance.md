# Archive performance Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Bound the work needed for similar PRs, counts, recent runs and cost reports.

**Architecture:** Maintain derived indexes outside canonical records. Support existing stores, isolate scopes, keep fallbacks and test operation counts.

**Tech Stack:** Python, object storage, pytest

---

[Shared requirements](../specs/2026-12-29-project-improvements.md). Use an isolated branch and bounded foreground checks. Run the focused tests before implementation and verify the missing behavior fails. Run again after changes. Review requirements and quality before integration.

### Task 1 — Archive performance

- [ ] Create tests/unit/test_archive_performance.py. Use a counting store with 10,000 keys. Check `assert store.listings <= 1` for five similar hits, stable totals, counts, pagination, updates, missing records and changed scope.

- [ ] Modify src/core/history.py, src/mcp_server/server.py and src/collector/storage.py. Batch unresolved hits in one listing, maintain a PR number to year lookup for new writes and incremental counts. Validate pointers and use the existing path for legacy data. Keep shared registry authorization checks.

- [ ] Verify indexed five-hit lookups on local and paginated storage use zero listings and at most 10 point reads for a static scope. Test interrupted writes, duplicate collection and recovery. Serialize counts under the collector lease and invalidate incomplete counts before writing, with a legacy rescan for repair. Run the focused performance tests and commit as Index history by PR number.

### Task 2 — Scoped reporting

- [ ] Update src/portal/reports.py and src/portal/api.py with a scoped, bounded index of display-safe run summaries and precomputed aggregates. Use indexed latest-first pages with offset plus limit. Reuse unchanged data, refresh after updates and document freshness, failure behavior and rebuild in docs/performance.md. No cross-scope totals. For 10,000 runs require zero backing-store reads or key visits on repeat requests within the freshness interval, on both storage backends. Publish complete snapshots atomically under a lock. Rebuild failed updates and ensure running records refresh.

- [ ] Run `uv run --offline --frozen --all-extras pytest -q tests/unit/test_archive_performance.py tests/unit/test_mcp.py tests/integration/test_portal_api.py`. Expect passing tests and bounded warm reads. Commit as Improve archive lookups and reporting.
