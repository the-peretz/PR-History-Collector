import argparse
import json
import sys
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from core.history import History
from providers.ai.budget import Budget, BudgetUnavailable
from .ask_cache import AskCache
from .reporting import MiningRun
from .mining import mine_records, require_model
from .rules_store import RepositoryBusy, approve_rules, import_legacy, locked, prefix, write_candidate


def state(history, repo, status):
    key = prefix(repo) + "state.json"
    history.store.write(key, json.dumps({"repo": repo, "status": status}).encode(), "application/json")


@contextmanager
def mining_lease(history, repo, model):
    try:
        with locked(history, repo):
            yield
    except RepositoryBusy:
        MiningRun(history, repo, model).record("skipped_locked")
        raise


def mine(history, repo, model):
    with mining_lease(history, repo, model):
        key = prefix(repo) + "state.json"
        if json.loads(history.store.read(key) or b"{}").get("status") not in ("pending", "failed", "running"):
            return

        run = MiningRun(history, repo, model)
        run.record("running")
        try:
            state(history, repo, "running")
            # Finding nothing in a non-empty archive is a result, not a fault. The previous candidate stays.
            cache = AskCache(history.store, repo)
            rules = mine_records(run.model, history.records(repo), counts=run.counts, allow_empty=True, cache=cache)
            digest = None
            if rules:
                digest = write_candidate(history, repo, rules)
                run.counts.written = True
            state(history, repo, "completed")
        except BaseException as exc:
            # A deadline or interrupt must not leave the run open.
            halted = isinstance(exc, BudgetUnavailable)
            run.record("spend_halted" if halted else "failed")
            state(history, repo, "failed")
            raise
        run.record("succeeded")
        print(json.dumps({"repo": repo, "rules_hash": digest, **asdict(run.counts), **run.model.usage()}))


def budget_closed(model):
    """A failed request closes the shared budget, so no later repository can be mined."""
    budget = getattr(model, "budget", None)
    return isinstance(budget, Budget) and budget.closed


def mine_all(history, repos, model, *, schedule):
    failed = []
    if schedule:
        # Schedule the entire allowlist before the first model call. A
        # failure or exhausted budget leaves later repositories retryable.
        for repo in repos:
            try:
                with mining_lease(history, repo, model):
                    state(history, repo, "pending")
            except Exception:
                print(f"Could not schedule {repo}", file=sys.stderr)
                failed.append(repo)
    for repo in [repo for repo in repos if repo not in failed]:
        try:
            mine(history, repo, model)
        except BudgetUnavailable:
            raise
        except Exception:
            print(f"Mining failed for {repo}", file=sys.stderr)
            failed.append(repo)
            if budget_closed(model):
                break
    if failed:
        raise RuntimeError("Could not mine all repositories")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="rules-miner")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for cmd in ("mine", "retry"):
        sub.add_parser(cmd).add_argument("--repo", help="Default to all REPOS")
    approve = sub.add_parser("approve")
    approve.add_argument("--repo", required=True)
    approve.add_argument("--hash", required=True)
    legacy = sub.add_parser("import-legacy")
    legacy.add_argument("--repo", required=True)
    legacy.add_argument("--file", required=True, type=Path, help="Local legacy rules.json")
    args = parser.parse_args(argv)
    try:
        history = History.from_env()
        if args.cmd == "approve":
            approve_rules(history, args.repo, args.hash)
            return
        if args.cmd == "import-legacy":
            repo = history.require(args.repo)
            digest = import_legacy(history, repo, json.loads(args.file.read_bytes()))
            print(json.dumps({"repo": repo, "rules_hash": digest, "approved": False}))
            return
        repos = [history.require(args.repo)] if args.repo else history.repos
        mine_all(history, repos, require_model(), schedule=args.cmd == "mine")
    except BudgetUnavailable:
        parser.exit(1, "Mining halted before exceeding AI_BUDGET_USD. Check the budget before retrying.\n")
    except Exception:
        if args.cmd == "import-legacy":
            parser.exit(1, "Check the legacy file, repository, evidence PRs, lease and storage access.\n")
        parser.exit(1, "Rules operation failed. Check AI_PROVIDER, budget, lease, records and candidate hash.\n")


if __name__ == "__main__":
    main()
