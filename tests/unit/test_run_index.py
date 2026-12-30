import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
import pytest_socket
from fastapi.testclient import TestClient

from portal import api, reports
from providers.storage.filesystem import FileStore

REPO = "example/widgets"


class Pages:
    def __init__(self):
        self.objects = {}

    def iter_keys(self, prefix):
        keys = [key for key in self.objects if key.startswith(prefix)]
        for offset in range(0, len(keys), 128):
            yield from keys[offset : offset + 128]

    def read(self, key):
        return self.objects.get(key)


@pytest.fixture
def portal(tmp_path, monkeypatch):
    pytest_socket.enable_socket()
    pytest_socket.disable_socket(allow_unix_socket=True)
    monkeypatch.setenv("PORTAL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(reports, "monotonic", lambda: 0, raising=False)
    app = api.create_app(lambda *args: True)
    app.dependency_overrides[api.require] = lambda: {}
    db = sqlite3.connect(tmp_path / "portal.db", isolation_level=None)
    try:
        db.execute("INSERT INTO repos(repo) VALUES (?)", (REPO,))
        with TestClient(app) as client:
            yield db, client
    finally:
        db.close()


def record(**kwargs):
    return json.dumps(
        dict(repos=[REPO], cost_basis="embedding_estimate", est_cost_usd=1, private="hidden") | kwargs
    ).encode()


@pytest.mark.parametrize("filesystem", [True, False])
def test_shared_index(portal, monkeypatch, filesystem):
    db, client = portal
    store = FileStore(api.storage().data_dir) if filesystem else Pages()
    monkeypatch.setattr(api, "make_store", lambda config: store)
    data = record(status="succeeded")
    if filesystem:
        folder = store.root / "_runs"
        folder.mkdir(mode=0o700)
    for number in range(10000):
        name = f"{number:05}.json"
        if filesystem:
            (folder / name).write_bytes(data)
        else:
            store.objects["_runs/" + name] = data

    visits = reads = 0
    original_iter, original_read = store.iter_keys, store.read

    def keys(prefix):
        nonlocal visits
        for key in original_iter(prefix):
            visits += key.startswith("_runs/")
            yield key

    def read(key):
        nonlocal reads
        reads += key.startswith("_runs/")
        return original_read(key)

    monkeypatch.setattr(store, "iter_keys", keys)
    monkeypatch.setattr(store, "read", read)
    first = client.get("/api/stored-runs?limit=1").json()
    assert first[0]["run_id"] == "09999" and "private" not in first[0]
    assert (visits, reads) == (10000, 10000)
    assert client.get("/api/stored-runs?offset=9999&limit=2").json()[0]["run_id"] == "00000"
    assert client.get("/api/stored-runs?offset=-1").status_code == 422
    assert client.get("/api/costs?breakdown=true").json()["total"] == 10000
    assert client.get("/api/repos?details=true").json()[0]["collection"]["status"] == "succeeded"
    assert (visits, reads) == (10000, 10000)


def ago(**delta):
    return (datetime.now(UTC) - timedelta(**delta)).isoformat()


@pytest.mark.parametrize(
    "started,expiry",
    [(ago(minutes=59), 5), (ago(days=30), 60), (ago(days=-30), 60), (None, 60), ("yesterday", 60)],
)
def test_only_recent_running_records_shorten_expiry(portal, monkeypatch, started, expiry):
    _, client = portal
    store = Pages()
    monkeypatch.setattr(api, "make_store", lambda config: store)
    store.objects["_runs/a.json"] = record(status="running", started_at=started)
    url = "/api/costs?breakdown=true"
    assert client.get(url).json()["total"] is None
    store.objects["_runs/b.json"] = record()
    monkeypatch.setattr(reports, "monotonic", lambda: 6)
    assert client.get(url).json()["total"] == (1 if expiry == 5 else None)
    monkeypatch.setattr(reports, "monotonic", lambda: 61)
    assert client.get(url).json()["total"] == 1


def test_rebuild_reads_only_new_and_running_records(portal, monkeypatch):
    db, client = portal
    store = Pages()
    monkeypatch.setattr(api, "make_store", lambda config: store)
    store.objects["_runs/done.json"] = record(status="succeeded")
    store.objects["_runs/gone.json"] = record(status="failed")
    store.objects["_runs/open.json"] = record(status="running")
    url = "/api/costs?breakdown=true"
    assert client.get(url).json()["total"] == 2
    read, original = [], store.read
    monkeypatch.setattr(store, "read", lambda key: read.append(key) or original(key))
    del store.objects["_runs/gone.json"]
    store.objects["_runs/open.json"] = record(status="succeeded")
    store.objects["_runs/new.json"] = record(status="succeeded")
    monkeypatch.setattr(reports, "monotonic", lambda: 61)
    assert client.get(url).json()["total"] == 3
    assert sorted(key for key in read if key.startswith("_runs/")) == ["_runs/new.json", "_runs/open.json"]
    # A different scope starts over.
    read.clear()
    db.execute("INSERT INTO repos(repo) VALUES ('example/other')")
    assert client.get(url).json()["total"] == 3
    assert len([key for key in read if key.startswith("_runs/")]) == 3


def test_rebuilds(portal, monkeypatch):
    db, client = portal
    store = Pages()
    monkeypatch.setattr(api, "make_store", lambda config: store)
    store.objects["_runs/a.json"] = record(status="running", started_at=ago(minutes=1))
    store.objects["_runs/b.json"] = record(repos=[REPO, "example/private"])

    def total():
        return client.get("/api/costs?breakdown=true").json()["total"]

    assert total() is None
    store.objects["_runs/a.json"] = record()
    monkeypatch.setattr(reports, "monotonic", lambda: 6)
    assert total() == 1
    db.execute("INSERT INTO repos(repo) VALUES ('example/private')")
    assert total() == 2
    db.execute("DELETE FROM repos WHERE repo='example/private'")
    assert total() == 1
    db.execute("INSERT INTO runs(repo, action, started, status) VALUES (?, 'collect', 1, 'running')", (REPO,))
    assert total() == 1
    store.objects.clear()
    db.execute("UPDATE runs SET status='failed',finished=5")
    assert total() is None
    store.objects["_runs/new.json"] = record()
    monkeypatch.setenv("DATA_DIR", "/different")
    assert total() == 1
    store.objects.clear()
    monkeypatch.setattr(reports, "monotonic", lambda: 70)
    assert total() is None


def test_failed_refresh_never_publishes_partial_results(portal, monkeypatch):
    _, client = portal
    store = Pages()
    monkeypatch.setattr(api, "make_store", lambda config: store)
    store.objects["_runs/z.json"] = record(started_at="2026-01-01T01:00:00Z")
    url = "/api/costs?breakdown=true"
    assert client.get(url).json()["total"] == 1
    monkeypatch.setattr(reports, "monotonic", lambda: 61)
    store.objects["_runs/a.json"] = record(started_at="2026-01-02T01:00:00Z")

    def interrupted(key):
        if key == "_runs/a.json":
            raise OSError
        return store.objects[key]

    with monkeypatch.context() as patch:
        patch.setattr(store, "read", interrupted)
        assert client.get(url).status_code == 503
    assert client.get(url).json()["total"] == 2
    assert client.get("/api/stored-runs?limit=1").json()[0]["run_id"] == "a"
