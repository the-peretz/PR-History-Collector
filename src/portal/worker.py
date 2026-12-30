"""Run the selected CLI in this process so its deadline survives a parent crash."""

import faulthandler
import os
import runpy
import signal
import sys

from core.registry import active_repos, enabled
from providers.storage import StorageConfig, make_store

# 20 and 21 are the collector's. 124 follows the timeout(1) convention, 143 is the usual code for SIGTERM.
DEADLINE_EXIT, STOP_EXIT = 124, 143
# Ahead of the one-hour limits on the subprocess and the Kubernetes Job, so cleanup can release the lease.
TIME_LIMIT = 3600 - 120
CLEANUP_LIMIT = 60


def stop(signum, frame):
    """Unwind so that `finally` blocks run."""
    # A later signal must not cut cleanup short.
    for each in (signal.SIGALRM, signal.SIGTERM):
        signal.signal(each, signal.SIG_IGN)
    # Ends the process from a watchdog thread even if cleanup hangs.
    faulthandler.dump_traceback_later(CLEANUP_LIMIT, exit=True)
    raise SystemExit(DEADLINE_EXIT if signum == signal.SIGALRM else STOP_EXIT)


def scheduled_scope(args):
    mining = args in (["rules_miner", "mine"], ["rules_miner", "retry"])
    if not mining and args != ["collector"]:
        raise SystemExit("Unsupported scheduled action")
    repos = active_repos(make_store(StorageConfig.from_env()), mining=mining)
    if not repos:
        return False
    os.environ["REPOS"] = ",".join(repos)
    if not mining:
        os.environ.update(FULL_BACKFILL="false", COLLECTOR_STRICT_EXIT="1", COLLECTOR_PORTAL_JOB="1")
    return True


def main():
    # Handlers, not default actions: the kernel ignores those for PID 1 in a container.
    signal.signal(signal.SIGALRM, stop)
    signal.signal(signal.SIGTERM, stop)
    signal.alarm(TIME_LIMIT)
    # A handler waits for native code to return. This thread does not, and `stop` re-arms it for cleanup.
    faulthandler.dump_traceback_later(TIME_LIMIT + CLEANUP_LIMIT, exit=True)
    sys.argv.pop(0)
    if sys.argv[0] not in {"collector", "knowledge_base", "rules_miner"}:
        raise SystemExit(2)
    if enabled() and not scheduled_scope(sys.argv):
        return
    runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
