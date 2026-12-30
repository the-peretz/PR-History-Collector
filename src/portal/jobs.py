import fcntl
import signal
import sqlite3
import subprocess
import sys
from uuid import uuid4

from fastapi import HTTPException

from .state import audit, now
from .worker import DEADLINE_EXIT

COMMANDS = {
    "collect": ["collector"],
    "backfill": ["collector"],
    "mine": ["rules_miner", "mine"],
    "retry-mine": ["rules_miner", "retry"],
    "init": ["knowledge_base", "--init"],
    "index": ["knowledge_base"],
    "retry-index": ["knowledge_base", "--retry"],
}


class IncompleteCollection(Exception):
    """Only fixed, credential-free messages may cross this boundary."""


def worker_command(executable, action, repo):
    argv = [executable, "-I", "-m", "portal.worker", *COMMANDS[action]]
    if action not in {"collect", "backfill", "init"}:
        argv.extend(["--repo", repo])
    return argv


def local_runner(action, repo, env, *, lock_fd):
    argv = worker_command(sys.executable, action, repo)
    result = subprocess.run(
        argv,
        env=env,
        pass_fds=(lock_fd,),
        timeout=3600,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # -SIGALRM: the alarm landed before the worker could handle it.
    if result.returncode in (DEADLINE_EXIT, -signal.SIGALRM):
        raise subprocess.TimeoutExpired(argv, 3600)
    if action in {"collect", "backfill"}:
        if result.returncode == 20:
            raise IncompleteCollection("Skipped because another collector holds the lock.")
        if result.returncode == 21:
            raise IncompleteCollection("Collection halted at the embedding spend limit.")
    return result.returncode == 0


def enqueue(state, background, runner, action, repo, env, user=None):
    job_name = None
    if hasattr(runner, "reconcile"):
        runner.reconcile(state)
        job_name = "history-" + uuid4().hex
    env = dict(env, JOB_NAME=job_name or "history-" + uuid4().hex, TRIGGER="portal")
    lock = None
    try:
        if runner is local_runner:
            # Close only. LOCK_UN would also release a surviving child's inherited lock.
            lock = state.path.with_name("worker.lock").open("a")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with state.connect() as db:
            row = db.execute(
                """INSERT INTO runs(repo,action,status,message,started,job_name)
                    VALUES(?,?,'running','',?,?) RETURNING *""",
                (repo, action, now(), env["JOB_NAME"]),
            ).fetchone()
            if action == "backfill":
                db.execute(
                    "UPDATE repos SET backfill_id=? WHERE repo=? AND state='pending_backfill'", (row["id"], repo)
                )
            if user is not None:
                audit(db, user, action, repo, f"Run #{row['id']}")
            if job_name:
                db.execute("INSERT INTO cluster_jobs VALUES (?,?)", (row["id"], job_name))
    except Exception as exc:
        if lock:
            lock.close()
        if isinstance(exc, (sqlite3.IntegrityError, BlockingIOError)):
            raise HTTPException(409, "A job is already running") from None
        raise

    if job_name:
        runner.submit(state, row["id"], job_name, action, repo, env)
        return dict(row)

    def execute():
        message = "Job failed. Check provider configuration, permissions, budget and repository locks."
        try:
            kwargs = {"lock_fd": lock.fileno()} if lock else {}
            if runner(action, repo, env, **kwargs):
                message = ""
        except IncompleteCollection as exc:
            message = str(exc)
        except subprocess.TimeoutExpired:
            message = "Job exceeded the time limit"
        except Exception:
            pass
        finally:
            if lock:
                lock.close()
        state.finish(row["id"], message)

    background.add_task(execute)
    return dict(row)
