"""Read only scoped, displayable metrics from collector and miner artifacts."""

import json
import math
import re
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Lock
from time import monotonic

from providers.storage.filesystem import FileStore
from rules_miner.rules_store import _verified, approved_rules

# Jobs are limited to an hour, so an older "running" record was left behind. The margin covers clock skew.
ACTIVE_SECONDS = 3600 + 300


def pr_count(history, repo):
    return history.count(repo)


def candidate(history, repo):
    doc = _verified(history, repo)
    if doc and doc["approved"]:
        doc["approved"] = approved_rules(history, repo).get("rules_hash") == doc["rules_hash"]
    return doc


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo:
            return parsed.astimezone(UTC).isoformat()
    except (ValueError, OverflowError):
        pass
    return None


def label(value, default=None):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", value) else default


def metric(value):
    return type(value) is int and 0 <= value < 2**63


def stored_run(history, run_id):
    if not label(run_id) or run_id in (".", ".."):
        return None
    raw = history.store.read(f"_runs/{run_id}.json")
    try:
        data = json.loads(raw or b"{}")
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("run_id", run_id) != run_id:
        return None
    repos = data.get("repos")
    if not isinstance(repos, list) or not repos or not all(isinstance(r, str) and r in history.repos for r in repos):
        return None
    counts = data.get("counts")
    amount = data.get("est_cost_usd")
    basis = label(data.get("cost_basis"))
    if not (metric(amount) or type(amount) is float and math.isfinite(amount) and 0 <= amount < 2**63):
        amount = None
    if not basis or data.get("status") == "running":
        amount = None
    return {
        "run_id": run_id,
        "repos": sorted(set(repos)),
        "kind": label(data.get("kind"), "collect"),
        "status": label(data.get("status"), "unknown"),
        "trigger": label(data.get("trigger")),
        "job_name": label(data.get("job_name")),
        "started_at": timestamp(data.get("started_at")),
        "ended_at": timestamp(data.get("ended_at")),
        "input_tokens": data.get("input_tokens") if metric(data.get("input_tokens")) else None,
        "output_tokens": data.get("output_tokens") if metric(data.get("output_tokens")) else None,
        "cost_basis": basis,
        "est_cost_usd": amount,
        "counts": {k: v for k, v in counts.items() if label(k) and metric(v)} if isinstance(counts, dict) else {},
    }


def recently_started(started):
    if not started:
        return False
    return abs((datetime.now(UTC) - datetime.fromisoformat(started)).total_seconds()) <= ACTIVE_SECONDS


def stored_runs(history, known=lambda run_id: None):
    for key in history.store.iter_keys("_runs/"):
        if key.startswith("_runs/") and key.endswith(".json"):
            if record := known(key[6:-5]) or stored_run(history, key[6:-5]):
                yield record


def breakdown(records):
    groups = {key: defaultdict(float) for key in ("by_month", "by_kind", "by_repo", "by_basis")}
    unpriced = 0
    total = 0.0
    for record in records:
        amount = record["est_cost_usd"]
        if amount is None:
            unpriced += 1
            continue
        total += amount
        groups["by_month"][(record["started_at"] or "Unknown")[:7]] += amount
        groups["by_kind"][record["kind"]] += amount
        groups["by_basis"][record["cost_basis"]] += amount
        for repo in record["repos"]:
            groups["by_repo"][repo] += amount / len(record["repos"])
    return {
        **groups,
        "total": total if groups["by_basis"] else None,
        "unpriced_runs": unpriced,
        "estimated_usd": groups["by_basis"].get("embedding_estimate"),
    }


def track_statuses(records, runs, latest):

    def update(repo, kind, started, status):
        if kind in {"collect", "backfill"}:
            group = "collection"
        elif kind in {"mine", "retry-mine"}:
            group = "mining"
        else:
            return
        previous = latest.get((repo, group))
        if not previous or (started or "") >= (previous["started_at"] or ""):
            latest[repo, group] = dict(started_at=started, status=status)

    terminal = set()
    legacy = defaultdict(list)
    for job in runs:
        if job["status"] == "running" or job["finished"] is None:
            continue
        kind = "mine" if job["action"] == "retry-mine" else job["action"]
        key = (job["repo"], kind)
        if job["job_name"]:
            terminal.add((key, job["job_name"]))
        else:
            legacy[key].append((job["started"], job["finished"]))

    def superseded(run):
        if run["status"] != "running" or len(run["repos"]) != 1:
            return False
        key = (run["repos"][0], run["kind"])
        if run["job_name"]:
            return (key, run["job_name"]) in terminal
        # Older portal workers had no correlation ID. Only infer a match for
        # untagged starts within that job's whole-second execution window.
        if run["trigger"] or not run["started_at"]:
            return False
        started = datetime.fromisoformat(run["started_at"]).timestamp()
        return any(begin <= started < end + 1 for begin, end in legacy.get(key, ()))

    for run in records:
        yield run
        if superseded(run):
            continue
        for repo in run["repos"]:
            update(repo, run["kind"], run["started_at"], run["status"])
    for run in runs:
        started = datetime.fromtimestamp(run["started"], UTC).isoformat()
        update(run["repo"], run["action"], started, run["status"])


def repository_details(history, rows, latest):
    for row in rows:
        repo = row["repo"]
        doc = candidate(history, repo)
        row.update(
            pr_count=pr_count(history, repo),
            collection=latest.get((repo, "collection")),
            mining=latest.get((repo, "mining")),
            rules="none" if not doc else "approved" if doc["approved"] else "candidate",
        )


def directory_stamp(store):
    if isinstance(store, FileStore):
        try:
            info = (store.root / "_runs").lstat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


class Snapshot:
    def __init__(self, history, jobs, active, previous=None):
        # An empty SQLite filename creates a private temporary database deleted on close.
        self.db = sqlite3.connect("", check_same_thread=False)
        self.active = active
        try:
            with self.db:
                self.db.execute("PRAGMA cache_size=-2048")
                self.db.execute(
                    "CREATE TABLE runs(started TEXT, id TEXT, summary TEXT, PRIMARY KEY(started,id)) WITHOUT ROWID"
                )
                self.db.execute("CREATE INDEX ids ON runs(id)")
                self.latest = {}
                self.costs = breakdown(track_statuses(self._summaries(history, previous), jobs, self.latest))
        except BaseException:
            self.db.close()
            raise
        self.expires = monotonic() + (5 if self.active else 60)

    def finished(self, run_id):
        """Finished records do not change, so a rebuild can take them from here instead of storage."""
        row = self.db.execute("SELECT summary FROM runs WHERE id=?", (run_id,)).fetchone()
        if row and (record := json.loads(row[0]))["status"] != "running":
            return record

    def _summaries(self, history, previous):
        for record in stored_runs(history, *([previous.finished] if previous else [])):
            self.active |= record["status"] == "running" and recently_started(record["started_at"])
            self.db.execute(
                "INSERT INTO runs VALUES (?,?,?)",
                (record["started_at"] or "", record["run_id"], json.dumps(record)),
            )
            yield record

    def page(self, limit, offset):
        rows = self.db.execute(
            "SELECT summary FROM runs ORDER BY started DESC,id DESC LIMIT ? OFFSET ?", (limit, offset)
        )
        return [json.loads(summary) for (summary,) in rows]


class RunIndex:
    """Keep one snapshot per app. Serialize replacement and use of the temporary connection."""

    def __init__(self, state):
        self.state = state
        self.lock = Lock()
        self.snapshot = None

    def close(self):
        with self.lock:
            if self.snapshot:
                self.snapshot.db.close()
                self.snapshot = None

    @contextmanager
    def open(self, history, config):
        with self.lock:
            with self.state.connect() as db:
                # The unique active-job index permits only one running portal job.
                last = db.execute("SELECT id,status FROM runs ORDER BY id DESC LIMIT 1").fetchone()
                key = config, history.repos, directory_stamp(history.store), tuple(last) if last else None
                if self.snapshot and key == self.key and monotonic() < self.snapshot.expires:
                    jobs = None
                else:
                    jobs = db.execute("SELECT * FROM runs JOIN repos USING(repo) ORDER BY id").fetchall()
            if jobs is not None:
                # Records carry over only within the same storage and scope.
                previous = self.snapshot if self.snapshot and key[:2] == self.key[:2] else None
                fresh = Snapshot(history, jobs, bool(last and last["status"] == "running"), previous)
                if self.snapshot:
                    self.snapshot.db.close()
                self.snapshot, self.key = fresh, key
            yield self.snapshot
