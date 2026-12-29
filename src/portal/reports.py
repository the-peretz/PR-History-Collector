"""Read only scoped, displayable metrics from collector and miner artifacts."""

import json
import math
import re
from collections import defaultdict
from datetime import UTC, datetime

from rules_miner.rules_store import _verified, approved_rules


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


def stored_runs(history):
    for key in history.store.iter_keys("_runs/"):
        if key.startswith("_runs/") and key.endswith(".json"):
            if record := stored_run(history, key[6:-5]):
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


def repository_details(history, rows, runs):
    latest = {}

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

    for run in stored_runs(history):
        if superseded(run):
            continue
        for repo in run["repos"]:
            update(repo, run["kind"], run["started_at"], run["status"])
    for run in runs:
        started = datetime.fromtimestamp(run["started"], UTC).isoformat()
        update(run["repo"], run["action"], started, run["status"])
    for row in rows:
        repo = row["repo"]
        doc = candidate(history, repo)
        row.update(
            pr_count=pr_count(history, repo),
            collection=latest.get((repo, "collection")),
            mining=latest.get((repo, "mining")),
            rules="none" if not doc else "approved" if doc["approved"] else "candidate",
        )
