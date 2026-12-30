from __future__ import annotations

import datetime as dt
import logging
from contextlib import nullcontext
from dataclasses import dataclass
from uuid import uuid4

from core.contracts import CollectionConfig, Source

from .records import build_record, estimate_embedding_tokens
from .storage import Storage
from .spend_state import SpendState
from .spend_guard import SpendGuard, SpendGuardNotSeeded, SpendLimitExceeded
from .github_client import DiffUnavailable
from . import metrics, progress
from .ingestion import Ingestion

NAMESPACE = "PRCollector"
# Window start recorded by a full backfill; sorts before any real one.
ALL_HISTORY = "0000-01-01T00:00:00Z"
log = logging.getLogger(__name__)


class ReservationFailed(RuntimeError):
    """Abort all collection before advancing beyond unbudgeted work."""


def _reserve(spend_state: SpendState | None, total: int) -> None:
    if spend_state is None:
        raise ReservationFailed("Missing managed spend state")
    try:
        spend_state.write_pending_tokens(total)
    except Exception as exc:
        raise ReservationFailed from exc


def parse_year(merged_at: str | None, created_at: str | None) -> int:
    src = merged_at or created_at
    if not src:
        return 0
    return int(src[:4])


def should_keep(node: dict, since_iso: str, full_backfill: bool) -> bool:
    if node["state"] != "MERGED":
        return False
    if full_backfill:
        return True
    return (node.get("mergedAt") or "") >= since_iso


def _since_iso(now_iso: str, months: int) -> str:
    now = dt.datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    since = now - dt.timedelta(days=30 * months)
    return since.isoformat().replace("+00:00", "Z")


@dataclass
class CollectionStats:
    collected: int = 0
    diff_unavailable: int = 0
    diff_from_files_fallback: int = 0
    repos_failed: int = 0
    repos_locked: int = 0

    @property
    def failed(self) -> bool:
        return bool(self.repos_failed or self.repos_locked)


def _watermark_after_skips(watermark: str | None, skipped_updated: list[str | None]) -> str | None:
    # The next run retries timestamps equal to the watermark.
    if not skipped_updated or any(not updated for updated in skipped_updated):
        return watermark
    return min(skipped_updated)


def _save_pr(
    gh: Source,
    storage: Storage,
    guard: SpendGuard | None,
    redact_fn,
    org: str,
    repo: str,
    node: dict,
    stats: CollectionStats,
    spend_state: SpendState | None,
) -> None:
    diff_unavailable = False
    try:
        diff = gh.get_diff(org, repo, node["number"])
    except DiffUnavailable:
        log.warning("diff_unavailable repo=%s/%s pr=%d", org, repo, node["number"])
        try:
            diff = gh.get_pull_files_patch(org, repo, node["number"])
            stats.diff_from_files_fallback += 1
            log.info("diff_from_files_fallback repo=%s/%s pr=%d", org, repo, node["number"])
        except DiffUnavailable:
            log.warning("files_patch_unavailable repo=%s/%s pr=%d", org, repo, node["number"])
            diff, diff_unavailable = "", True
    record = build_record(node, diff, redact_fn, diff_unavailable=diff_unavailable)
    tokens = estimate_embedding_tokens(org, repo, record) if guard is not None else 0
    year = parse_year(node.get("mergedAt"), node.get("createdAt"))
    if guard is not None:
        # Reserve before publishing. A failed PUT may still have reached
        # S3, so retain the estimate even when write_record raises.
        _reserve(spend_state, guard.tokens + tokens)
    try:
        storage.write_record(org, repo, year, node["number"], record)
        stats.collected += 1
        if diff_unavailable:
            stats.diff_unavailable += 1
    finally:
        if guard is not None:
            guard.add_tokens(tokens)


def _collect_repo(
    cfg: CollectionConfig,
    gh: Source,
    storage: Storage,
    guard: SpendGuard | None,
    redact_fn,
    org: str,
    repo: str,
    since_iso: str,
    stats: CollectionStats,
    spend_state: SpendState | None,
) -> bool:
    """Save a retry checkpoint and return False if any PR was skipped."""
    ckpt = storage.read_checkpoint(org, repo)
    # Older injected adapters hold only one cursor and a watermark, and keep that behaviour.
    extended = "backfill_cursor" in ckpt
    if not extended:
        resume_cursor = ckpt["resume_cursor"]
    elif cfg.full_backfill:
        resume_cursor = ckpt["backfill_cursor"]
    else:
        # A cursor saved without its window has no known mode, so it may belong to a backfill. One saved
        # for a narrower window has already passed over PRs that are now wanted.
        scanned_since = ckpt["resume_since"]
        resume_cursor = ckpt["resume_cursor"] if scanned_since and scanned_since <= since_iso else None
    stored = ckpt["watermark"]
    # The watermark says nothing about PRs older than the window it was built with. Checkpoints written
    # before the window was recorded are trusted, so upgrading does not rescan everything.
    covered = ckpt.get("covered_since")
    watermark = None if covered and since_iso < covered else stored

    # A resumed backfill never sees what moved above its cursor. `head` is the newest update seen when
    # the current walk started; `floor` is where a catch-up walk for an earlier head stops.
    head = ckpt.get("backfill_head")
    floor = ckpt.get("backfill_floor")

    def save(cursor: str | None, mark: str | None, mark_since: str | None, clean: bool = False) -> None:
        extra = {}
        if extended and cfg.full_backfill:
            # A clean backfill has saved everything a collection cursor was still to reach.
            kept, kept_since = (None, None) if clean else (ckpt["resume_cursor"], ckpt["resume_since"])
            extra = {"resume_since": kept_since, "backfill_cursor": cursor}
            extra |= {"backfill_head": head, "backfill_floor": floor}
            cursor = kept
        elif extended:
            extra = {"resume_since": since_iso if cursor else None, "backfill_cursor": ckpt["backfill_cursor"]}
            extra |= {"backfill_head": ckpt.get("backfill_head"), "backfill_floor": ckpt.get("backfill_floor")}
        if extended:
            extra["covered_since"] = mark_since
        storage.write_checkpoint(org, repo, cursor, mark, **extra)

    log.info("repo_start repo=%s/%s resuming=%s", org, repo, resume_cursor is not None)
    max_updated = stored
    pages = 0
    repo_collected = 0
    scanned = 0
    skipped = 0
    skipped_updated: list[str | None] = []
    # Set when this window leaves out a merge that the recorded one still promises.
    narrowed = False

    while True:
        stop_below = floor if cfg.full_backfill else max(since_iso, watermark or since_iso)
        reached_seen = False
        for index, page in enumerate(gh.iter_pr_pages(org, repo, resume_cursor)):
            pages += 1
            if index == 0 and resume_cursor is None:
                head = max((n["updatedAt"] for n in page["nodes"] if n.get("updatedAt")), default=None)
            for node in page["nodes"]:
                updated = node.get("updatedAt")
                if stop_below and updated and updated < stop_below:
                    reached_seen = True
                    break
                scanned += 1
                if updated and (max_updated is None or updated > max_updated):
                    max_updated = updated
                try:
                    if not should_keep(node, since_iso, cfg.full_backfill):
                        merged_at = node.get("mergedAt") or ""
                        if covered and node["state"] == "MERGED" and covered <= merged_at < since_iso:
                            narrowed = True
                        continue
                    before = stats.collected
                    _save_pr(gh, storage, guard, redact_fn, org, repo, node, stats, spend_state)
                    repo_collected += stats.collected - before
                except (SpendLimitExceeded, ReservationFailed):
                    raise
                except Exception as exc:
                    skipped += 1
                    skipped_updated.append(updated)
                    log.error(
                        "pr_failed repo=%s/%s pr=%s error=%s",
                        org,
                        repo,
                        node.get("number"),
                        type(exc).__name__,
                    )
            # Only a fresh full backfill scans the entire GraphQL connection.
            total = page.get("totalCount") if cfg.full_backfill and not resume_cursor and not floor else None
            progress.publish(getattr(storage, "store", None), f"{org}/{repo}", scanned, repo_collected, total)
            if reached_seen:
                break
            # Keep the last complete page as the resume point until all retries are resolved.
            if not skipped:
                save(page["pageInfo"]["endCursor"], stored, covered)

        if extended and cfg.full_backfill and resume_cursor and not skipped:
            # Catch up from the first page. Recorded before walking, so an interruption cannot lose it.
            floor, head, resume_cursor = head or floor, None, None
            save(None, stored, covered)
        elif not cfg.full_backfill and resume_cursor and not scanned:
            # Nothing past the cursor is wanted any more, but merges above it may be waiting.
            resume_cursor = None
        else:
            break

    head = floor = None
    # Stopping at a watermark inside the window keeps the older coverage; otherwise it starts at this window.
    if cfg.full_backfill:
        new_covered = ALL_HISTORY
    elif watermark and watermark >= since_iso and not narrowed:
        new_covered = min(covered or since_iso, since_iso)
    else:
        new_covered = since_iso

    if skipped:
        new_watermark = _watermark_after_skips(stored, skipped_updated)
        # Claim nothing new after a failed backfill, or when there is no timestamp to retry from.
        if cfg.full_backfill or not all(skipped_updated):
            new_covered = covered
        save(None, new_watermark, new_covered)
        log.info(
            "repo_done repo=%s/%s collected=%d pages=%d watermark=%s",
            org,
            repo,
            repo_collected,
            pages,
            new_watermark,
        )
        return False

    save(None, max_updated, new_covered, clean=True)
    log.info("repo_done repo=%s/%s collected=%d pages=%d watermark=%s", org, repo, repo_collected, pages, max_updated)
    return True


def collect_repositories(
    cfg: CollectionConfig,
    gh: Source,
    storage: Storage,
    guard: SpendGuard | None,
    redact_fn,
    now_iso: str,
    stats: CollectionStats,
    run_id: str,
    spend_state: SpendState | None = None,
) -> None:
    since_iso = _since_iso(now_iso, cfg.since_months)
    # Older injected storage adapters only implement the checkpoint and record methods.
    store = getattr(storage, "store", None)
    for repo_full in cfg.repos:
        org, repo = repo_full.lower().split("/", 1)
        try:
            lease = store.lease(org, repo, run_id) if store is not None else nullcontext(True)
            with lease as acquired:
                if not acquired:
                    stats.repos_locked += 1
                    log.warning("repo_locked repo=%s/%s", org, repo)
                    continue
                clean = _collect_repo(
                    cfg, gh, storage, guard, redact_fn, org, repo, since_iso, stats, spend_state
                )
        except (SpendLimitExceeded, ReservationFailed):
            raise
        except Exception as exc:
            stats.repos_failed += 1
            log.error("repo_failed repo=%s/%s error=%s", org, repo, type(exc).__name__)
        else:
            if not clean:
                stats.repos_failed += 1
                log.error("repo_failed repo=%s/%s reason=pr_skipped", org, repo)


def run(
    cfg, gh: Source, storage: Storage, guard: SpendGuard, cw, agent, redact_fn, now_iso: str, *, spend_state
) -> dict:
    """Collect repositories and start ingestion within the configured spend limit.

    Verify pending tokens before collection and only reset them once ingestion starts.
    """
    stats = CollectionStats()
    halted = False
    attempted = False
    job_id = None
    completed = False
    state_write_failed = False

    try:
        stored = spend_state.read_pending_tokens()
        if guard.tokens < stored:
            raise SpendGuardNotSeeded(
                f"spend guard not seeded from spend state: guard.tokens={guard.tokens} stored={stored}"
            )
        job = Ingestion.load(spend_state.store, cfg.kb_id, cfg.kb_data_source_id, cfg.repos, collecting=True)
        if job.status == "accepted":
            raise RuntimeError("Reconcile outstanding spend before collecting")
        job.repos = sorted(set(job.repos).union(repo.lower() for repo in cfg.repos))
        job.save(spend_state.store)
        try:
            if guard.tokens > stored:
                _reserve(spend_state, guard.tokens)
            guard.check()
            collect_repositories(cfg, gh, storage, guard, redact_fn, now_iso, stats, uuid4().hex, spend_state)
        except ReservationFailed:
            log.error("spend_state_write_failed")
            state_write_failed = True
        except SpendLimitExceeded as exc:
            halted = True
            log.warning("spend_halt spent_usd=%.2f", exc.spent_usd)
        if not halted and not state_write_failed:
            job.refresh(agent, spend_state)
            job_id = job.dispatch(agent, spend_state, guard.tokens, guard.limit_usd)
            attempted = True
        completed = True
    finally:
        run_failed = not completed or stats.failed or state_write_failed
        ingestion_skipped = attempted and job_id is None
        try:
            metrics.emit_many(
                cw,
                NAMESPACE,
                [
                    ("PRsCollected", float(stats.collected), "Count"),
                    ("PRsDiffUnavailable", float(stats.diff_unavailable), "Count"),
                    ("PRsDiffFromFilesFallback", float(stats.diff_from_files_fallback), "Count"),
                    ("ReposFailed", float(stats.repos_failed), "Count"),
                    ("RunFailed", float(run_failed), "Count"),
                    ("SpendHalt", float(halted), "Count"),
                    ("IngestionSkipped", float(ingestion_skipped), "Count"),
                    ("EmbeddingSpendUSD", guard.spent_usd, "None"),
                ],
            )
        except Exception:
            log.error("metrics_emit_failed")

    return {
        "collected": stats.collected,
        "diff_unavailable": stats.diff_unavailable,
        "diff_from_files_fallback": stats.diff_from_files_fallback,
        "repos_failed": stats.repos_failed,
        "repos_locked": stats.repos_locked,
        "halted": halted,
        "ingestion_job_id": job_id,
        "ingestion_skipped": ingestion_skipped,
        "run_failed": run_failed,
    }
