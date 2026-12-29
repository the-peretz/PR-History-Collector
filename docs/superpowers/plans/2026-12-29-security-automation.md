# Security automation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Detect vulnerable dependencies and images, and ship verifiable software inventories.

**Architecture:** Use repository-native alerts plus scheduled Actions. Bind image analysis to the actual digest and signed release files to the publishing commit.

**Tech Stack:** GitHub Actions, CodeQL, Dependabot, Trivy, SPDX

---

[Shared requirements](../specs/2026-12-29-project-improvements.md). Use an isolated branch and bounded foreground checks. Run the focused tests before implementation and verify the missing behavior fails. Run again after changes. Review requirements and quality before integration.

### Task 1 — Security automation

- [x] Create tests/unit/test_security_workflows.py. Verify permissions, pinned actions, immutable inputs, schedule, SBOM inclusion in hashes and signing. Extend tests/unit/test_distribution.py for new files.

- [x] Create .github/workflows/security.yml. Run weekly and on manual dispatch. Audit locked dependencies, check secrets and scan the published container by digest. Avoid executing untrusted code with write access. Include useful severity summaries and bounded job timeouts.

- [x] Update .github/workflows/release.yml. Generate machine-readable SBOMs, sign and checksum published files, scan both image platforms and preserve the retry and promotion guards. Document verification and failure handling in docs/distribution.md.

- [x] Run `actionlint` and `uv run --offline --frozen --all-extras pytest -q tests/unit/test_security_workflows.py tests/unit/test_distribution.py`. Expect all green. Commit as Audit dependencies and publish signed inventories.

- [x] Enable repository Dependabot alerts and CodeQL default setup via GitHub API. Confirm status.

- [x] Run scheduled checks manually once merged and triage findings. No production secrets or publishing a new version during verification.

### Follow-up — Security reporting

The first manual run completed and its results were triaged privately.
Keep [reporting guidance](../../../SECURITY.md) in effect for automation.

- [x] Test that reports preserve failures without printing package or finding details.
- [x] Show aggregate counts for each image platform. Document how maintainers can reproduce a scan in private.
- [x] Check the workflows with actionlint and focused tests.
