from unittest.mock import Mock

import pytest

from core.history import History
from providers.storage.filesystem import FileStore
from providers.storage.s3 import S3Store


PREFIX = "prs/org=a/repo=b/"


def test_local_history(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    with pytest.raises(ValueError):
        History.from_env()
    monkeypatch.setenv("REPOS", "A/B,a/b")
    history = History.from_env()
    assert history.repos == ("a/b",)
    assert history.require("A/B") == "a/b"
    assert history.record("a/b", 4) is None
    for key in (PREFIX + "year=2022/4.json", "prs/org=a/repo=bad/year=2022/5.json", PREFIX + "junk"):
        history.store.write(key, b'{"number":4}', "application/json")
    assert list(history.records("a/B")) == [{"number": 4}]
    assert history.record("a/b", 4) == {"number": 4}
    with pytest.raises(ValueError):
        history.record("a/b", True)
    with pytest.raises(ValueError):
        list(history.records("a/bad"))
    history.store.write(PREFIX + "year=2022/4.json", b'{"number":5}', "application/json")
    with pytest.raises(ValueError):
        history.record("a/b", 4)


def test_list_refuses_symlinks(tmp_path):
    store = FileStore(tmp_path)
    store.write("dir/obj", b"x", "text/plain")
    (tmp_path / "dir/link").symlink_to(tmp_path / "dir/obj")
    with pytest.raises((OSError, ValueError)):
        list(store.iter_keys("dir/"))


def test_paginated_s3_boundary():
    client = Mock()
    pages = client.get_paginator.return_value
    key = PREFIX + "year=2022/6.json"
    pages.paginate.return_value = [
        {"Contents": [{"Key": "prs/org=a/repo=bb/year=2022/6.json"}]},
        {},
        {"Contents": [{"Key": PREFIX + "../6.json"}, {"Key": key}]},
    ]
    client.get_object.return_value = {"Body": Mock(read=lambda: b'{"number":6}')}
    history = History(S3Store("test", client), ["a/b"])
    assert list(history.records("a/b")) == [{"number": 6}]
    pages.paginate.assert_called_once_with(Bucket="test", Prefix=PREFIX)
    client.get_object.assert_called_once_with(Bucket="test", Key=key)


def test_records_follow_pr_number(s3):
    for year, number in ((2025, 2), (2025, 10), (2024, 11), (2026, 1)):
        s3.put_object(Bucket="test", Key=f"{PREFIX}year={year}/{number}.json", Body=b'{"number":%d}' % number)
    history = History(S3Store("test", s3), ["a/b"])
    assert [record["number"] for record in history.records("a/b")] == [1, 2, 10, 11]


def test_disappearing_temp_does_not_hide_later_keys(tmp_path, monkeypatch):
    store = FileStore(tmp_path)
    store.write("dir/obj", b"x", "text/plain")
    monkeypatch.setattr("providers.storage.filesystem.os.listdir", lambda fd: [".gone.tmp", "obj"])
    assert list(store.iter_keys("dir/")) == ["dir/obj"]
