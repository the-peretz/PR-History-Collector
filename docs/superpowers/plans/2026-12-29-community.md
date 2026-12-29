# Community and readiness Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the architecture, project status, contribution options and validation milestones visible.

**Architecture:** Keep roadmap and diagram in the repository, linked to GitHub milestones. Confirm account settings independently of file changes.

**Tech Stack:** Markdown, Mermaid, GitHub CLI

---

[Shared requirements](../specs/2026-12-29-project-improvements.md). Use an isolated branch and bounded foreground checks. Run the focused tests before implementation and verify the missing behavior fails. Run again after changes. Review requirements and quality before integration.

### Task 1 — Community and readiness

- [x] Check README.md, ROADMAP.md, docs/architecture.md and issue tracker for missing or duplicate content. Verify the active owner before mutations.

- [x] Add workflow, release, package and license badges and a linked Mermaid data flow diagram. Show the GitHub App, history, optional AI, human approval and MCP boundaries. Document measurable milestones for 0.1.2, 0.2.0, 0.3.0 and 1.0.0 including live collection, model, OIDC, cluster recovery, upgrade and rollback checks.

- [x] Enable Discussions and create the four milestones. Use `gh issue list --state all` before opening at least three small beginner issues with clear acceptance tests. Verify the custom social preview and report any browser-only step.

- [ ] Upload [the social card](../../../site/social.png) in [GitHub settings](https://github.com/the-peretz/PR-History-Collector/settings) using an authenticated administrator browser. Confirm the custom preview is active.

- [x] Check links and public settings with `gh repo view`, `gh issue list` and `gh api repos/the-peretz/PR-History-Collector/milestones`. Commit as Publish roadmap and contributor guidance.
