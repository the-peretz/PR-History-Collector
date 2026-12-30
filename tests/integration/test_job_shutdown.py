"""The real worker, stopped by its time limit or a stop signal, must give up its repository lease."""

import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

# Runs in the child: in-memory S3 with marker files, a mining job that never finishes listing and shortened limits.
HARNESS = """
import ctypes, faulthandler, signal, sys, time
from pathlib import Path

mode, marks, tests = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
sys.path.insert(0, tests)
from conftest import RecordingS3
import providers.storage
from portal import worker


class S3(RecordingS3):
    def put_object(self, **kwargs):
        result = super().put_object(**kwargs)
        if kwargs["Key"].endswith(".lock"):
            (marks / "lease").touch()
        return result

    def delete_object(self, **kwargs):
        while mode == "stuck" and (marks / "busy").exists():
            time.sleep(1)
        super().delete_object(**kwargs)
        (marks / "lease").unlink()

    def paginate(self, **kwargs):
        (marks / "busy").touch()
        if mode == "native":
            # Locking a held mutex restarts after a signal, so no Python handler gets to run.
            libc = ctypes.CDLL(None)
            mutex = ctypes.create_string_buffer(128)
            libc.pthread_mutex_init(mutex, None)
            libc.pthread_mutex_lock(mutex)
            libc.pthread_mutex_lock(mutex)
        time.sleep(60)


store = S3()
providers.storage.aws_client = lambda *args, **kwargs: store
alarm, watchdog = signal.alarm, faulthandler.dump_traceback_later
if mode != "stop":
    signal.alarm = lambda seconds: alarm(4 if seconds > 600 else seconds)
# The watchdog armed at startup must stay behind the alarm; only the native case needs it to fire.
startup = 6 if mode == "native" else 60
faulthandler.dump_traceback_later = lambda seconds, **kwargs: watchdog(startup if seconds > 600 else 2, **kwargs)
sys.argv = ["portal.worker", "rules_miner", "mine", "--repo", "example/widgets"]
worker.main()
"""


@pytest.fixture
def start(tmp_path, monkeypatch):
    for name, value in dict(
        STORAGE_PROVIDER="s3",
        S3_BUCKET="history",
        AWS_REGION="eu-west-1",
        REPOS="example/widgets",
        AI_PROVIDER="ollama",
        AI_MODEL="example",
    ).items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("SHARED_REGISTRY", raising=False)
    script = tmp_path / "harness.py"
    script.write_text(HARNESS)
    children = []

    def run(mode):
        tests = str(Path(__file__).parents[1])
        child = subprocess.Popen(
            [sys.executable, str(script), mode, str(tmp_path), tests], stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        children.append(child)
        return child

    yield run
    for child in children:
        child.kill()
        child.communicate()


def wait_until_busy(tmp_path, child):
    end = time.monotonic() + 20
    while not (tmp_path / "busy").exists():
        assert child.poll() is None and time.monotonic() < end, child.stderr.read() if child.poll() else "not busy"
        time.sleep(0.05)
    assert (tmp_path / "lease").exists()


def test_time_limit_releases_lease(start, tmp_path):
    child = start("limit")
    wait_until_busy(tmp_path, child)
    assert child.wait(20) == 124
    assert not (tmp_path / "lease").exists()


def test_stop_signal_releases_lease(start, tmp_path):
    child = start("stop")
    wait_until_busy(tmp_path, child)
    child.send_signal(signal.SIGTERM)
    assert child.wait(20) == 143
    assert not (tmp_path / "lease").exists()


def test_stuck_cleanup_still_ends_the_worker(start, tmp_path):
    child = start("stuck")
    wait_until_busy(tmp_path, child)
    assert child.wait(20) == 1
    assert b"Timeout" in child.stderr.read()


def test_job_blocked_in_native_code_is_still_ended(start, tmp_path):
    child = start("native")
    wait_until_busy(tmp_path, child)
    assert child.wait(20) == 1
    assert b"Timeout" in child.stderr.read()


# Runs in the child against the real S3 store on moto: the time limit ends a mining job, then a retry takes the lease.
RETRY_HARNESS = """
import faulthandler, signal, sys, time

from moto import mock_aws

import providers.storage
from portal import worker


def lease():
    store = providers.storage.make_store(providers.storage.StorageConfig.from_env())
    return store.lease("example", "widgets", "retry")


def listing(**kwargs):
    with lease() as acquired:
        print("held" if not acquired else "free", flush=True)
    time.sleep(60)


with mock_aws():
    client = providers.storage.aws_client("s3", "eu-west-1")
    client.create_bucket(Bucket="history", CreateBucketConfiguration={"LocationConstraint": "eu-west-1"})
    client.meta.events.register("before-call.s3.ListObjectsV2", listing)
    providers.storage.aws_client = lambda *args, **kwargs: client
    alarm = signal.alarm
    signal.alarm = lambda seconds: alarm(2)
    sys.argv = ["portal.worker", "rules_miner", "mine", "--repo", "example/widgets"]
    try:
        worker.main()
    except SystemExit as exc:
        faulthandler.cancel_dump_traceback_later()
        print(exc.code, flush=True)
    with lease() as acquired:
        print("taken" if acquired else "busy", flush=True)
"""


def test_retry_takes_the_s3_lease_right_after_the_time_limit(start, tmp_path):
    (tmp_path / "harness.py").write_text(RETRY_HARNESS)
    child = start("retry")
    out, err = child.communicate(timeout=30)
    assert out.decode().split() == ["held", "124", "taken"], err.decode()
