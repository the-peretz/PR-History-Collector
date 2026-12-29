"""Best-effort collection telemetry. Never persist PR text, cursors or credentials."""
import json
import os
import re
from contextlib import suppress


def _key(job):
    if job and re.fullmatch(r"history-[a-f0-9]{32}", job):
        return f"_runs/progress/{job}.json"


def publish(store, repo, scanned, saved, total):
    job = os.getenv("JOB_NAME")
    if os.getenv("TRIGGER") != "portal" or not (key := _key(job)):
        return
    doc = dict(repo=repo.lower(), job=job, scanned=scanned, saved=saved, total=total)
    # A missing telemetry permission must never fail collection or move its checkpoint.
    with suppress(Exception):
        store.write(key, json.dumps(doc).encode(), "application/json")


def read_progress(store, run, now):
    job = run.get("job_name")
    if not (key := _key(job)):
        return None
    try:
        doc = json.loads(store.read(key) or b"{}")
        if doc["repo"] != run["repo"] or doc["job"] != job:
            return None
        scanned, saved, total = doc["scanned"], doc["saved"], doc["total"]
        if not all(type(n) is int and 0 <= n < 2**53 for n in (scanned, saved)) or saved > scanned:
            return None
        if type(total) is not int or not scanned <= total < 2**53:
            total = None
        elapsed = max(0, now - run["started"])
        eta = round(elapsed * (total - scanned) / scanned) if total and scanned and elapsed else None
        return dict(scanned=scanned, saved=saved, total=total, elapsed=elapsed, eta=eta)
    except (KeyError, TypeError, ValueError, RecursionError):
        return None
