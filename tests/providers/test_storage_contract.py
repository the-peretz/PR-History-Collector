import json
import os
import stat
from contextlib import ExitStack

import pytest

from collector.storage import Storage
from providers.storage.filesystem import FileStore
from providers.storage.s3 import S3Store


@pytest.fixture(params=["filesystem", "s3"])
def store(request, tmp_path, s3):
    return FileStore(tmp_path / "lake") if request.param == "filesystem" else S3Store("lake", s3)


def test_replacement_and_missing(store):
    assert store.read("dir/item") is None
    for value in (b"first", b"", b"\x00\xff"):
        store.write("dir/item", value, "application/octet-stream")
        assert store.read("dir/item") == value


def test_checkpoint_and_records(store):
    storage = Storage.from_store(store)
    assert storage.store is store
    keys = ("resume_cursor", "watermark", "resume_since", "backfill_cursor", "covered_since")
    empty = dict.fromkeys(keys + ("backfill_head", "backfill_floor"))
    assert storage.read_checkpoint("Org", "Repo") == empty
    storage.write_checkpoint("Org", "Repo", "next", "then")
    assert storage.read_checkpoint("org", "repo") == empty | {"resume_cursor": "next", "watermark": "then"}
    record = {"number": 9, "title": "Example"}
    storage.write_record("Org", "Repo", 2025, 9, record)
    assert json.loads(store.read("prs/org=org/repo=repo/year=2025/9.json")) == record
    assert store.read("kb/org=org/repo=repo/year=2025/9.md").startswith(b"# PR #9:")
    assert store.read("kb/org=org/repo=repo/year=2025/9.md.metadata.json")


def test_exclusion_and_release(store):
    with pytest.raises(RuntimeError):
        with store.lease("Org", "Repo", "first") as held:
            assert held
            with store.lease("org", "repo", "second") as competing:
                assert not competing
            with store.lease("org", "other", "second") as independent:
                assert independent
            raise RuntimeError
    with store.lease("org", "repo", "third") as held:
        assert held


def test_stale_takeover_preserves_new_holder(s3):
    store = S3Store("lake", s3)
    with ExitStack() as replacement:
        with store.lease("org", "repo", "original") as held:
            assert held
            (key,) = s3.objects
            s3.objects[key] = b'{"acquired_at":"2000-01-01T00:00:00Z"}'
            assert replacement.enter_context(store.lease("Org", "Repo", "replacement"))
        assert json.loads(s3.objects[key])["run_id"] == "replacement"
    assert not s3.objects


def test_refuse_symlink_root(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    with pytest.raises(ValueError):
        FileStore(link)


@pytest.mark.parametrize("step", ["fsync", "replace"])
def test_interrupted_write(tmp_path, monkeypatch, step):
    root = tmp_path / "lake"
    store = FileStore(root)
    store.write("dir/item", b"previous", "text/plain")
    for path in (root, root / "dir", root / "dir/item"):
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0

    def interrupt(*args, **kwargs):
        raise OSError("interrupted")

    monkeypatch.setattr(os, step, interrupt)
    with pytest.raises(OSError, match="interrupted"):
        store.write("dir/item", b"new", "text/plain")
    assert store.read("dir/item") == b"previous"
    assert list((root / "dir").iterdir()) == [root / "dir/item"]


@pytest.mark.parametrize("key", ["", "/absolute", "../escape", "a/../escape", "./x", "a//b", "a/", "a\\b"])
def test_invalid_key(tmp_path, key):
    store = FileStore(tmp_path)
    with pytest.raises(ValueError):
        store.read(key)
    with pytest.raises(ValueError):
        store.write(key, b"x", "text/plain")


def test_refuse_symlinks(tmp_path):
    store = FileStore(tmp_path)
    outside = tmp_path / "target"
    outside.mkdir()
    (outside / "data").write_bytes(b"original")
    (tmp_path / "parent").symlink_to(outside)
    (tmp_path / "file").symlink_to(outside / "data")
    for key in ("parent/data", "file"):
        with pytest.raises((OSError, ValueError)):
            store.read(key)
        with pytest.raises((OSError, ValueError)):
            store.write(key, b"bad", "text/plain")
    assert (outside / "data").read_bytes() == b"original"
    assert (tmp_path / "file").is_symlink()


@pytest.mark.parametrize("mode", [0o750, 0o701])
def test_refuse_shared_root_without_changing_permissions(tmp_path, mode):
    root = tmp_path / "lake"
    root.mkdir()
    root.chmod(mode)
    with pytest.raises(PermissionError):
        FileStore(root)
    assert stat.S_IMODE(root.stat().st_mode) == mode


@pytest.mark.parametrize("shared", ["lake", "lake/dir"])
def test_recheck_private_directories_on_access(tmp_path, shared):
    root = tmp_path / "lake"
    root.mkdir(mode=0o700)
    (root / "dir").mkdir(mode=0o700)
    store = FileStore(root)
    store.write("dir/item", b"before", "text/plain")
    assert store.read("dir/item") == b"before"

    (tmp_path / shared).chmod(0o755)
    with pytest.raises(PermissionError):
        store.read("dir/item")
    with pytest.raises(PermissionError):
        store.write("dir/item", b"after", "text/plain")
    assert (root / "dir/item").read_bytes() == b"before"
    assert stat.S_IMODE((tmp_path / shared).stat().st_mode) == 0o755


def test_refuse_other_owner(tmp_path, monkeypatch):
    root = tmp_path / "lake"
    root.mkdir(mode=0o700)
    other_uid = os.geteuid() + 1
    monkeypatch.setattr(os, "geteuid", lambda: other_uid)
    with pytest.raises(PermissionError):
        FileStore(root)
