import json
from unittest.mock import Mock

import pytest

from collector.storage import Storage
from core.history import History
from mcp_server.server import make_tool_impls
from portal.reports import pr_count
from providers.storage.filesystem import FileStore
from providers.storage.s3 import S3Store

REPO = "a/b"
PREFIX = "prs/org=a/repo=b/"
INDEX = "_index/archive/org=a/repo=b/"
RANKED = [9999, 3, 10000, 55, 5001]


def similar(store, numbers):
    lookup = Mock(return_value=[{"repo": REPO, "pr_number": n, "score": 1} for n in numbers])
    tools = make_tool_impls(History(store, [REPO]), lookup)
    return [row["number"] for row in tools["get_similar_prs"]("patch", [], REPO)]


def test_large_paginated_archive(s3):
    store = S3Store("bucket", s3)
    for n in range(1, 10001):
        s3.objects[f"{PREFIX}year=2024/{n}.json"] = json.dumps({"number": n}).encode()
    s3.get_paginator = Mock(wraps=s3.get_paginator)
    s3.get_object = Mock(wraps=s3.get_object)
    assert similar(store, [10001, *RANKED]) == RANKED
    assert s3.get_paginator.call_count == 1

    writer = Storage.from_store(store)
    for n in RANKED:
        writer.write_record("a", "b", 2024, n, {"number": n})
    writer.write_record("a", "b", 2025, 10001, {"number": 10001})
    assert s3.get_paginator.call_count == 2
    s3.get_paginator.reset_mock()
    s3.get_object.reset_mock()
    assert similar(store, [*RANKED, 2, 6]) == RANKED
    assert s3.get_object.call_count <= 10
    assert pr_count(History(store, [REPO]), REPO) == 10001
    s3.get_paginator.assert_not_called()


@pytest.mark.parametrize(
    "pointer", [b"null", b"../c", b"2023", b"true", b'{"key":"prs/org=a/repo=c/year=2024/3.json"}']
)
def test_pointer_fallback_and_scope(tmp_path, pointer):
    store = FileStore(tmp_path)
    history = History(store, [REPO])
    store.write(PREFIX + "year=2024/3.json", b'{"number":3}', "application/json")
    store.write(INDEX + "3.json", pointer, "application/json")
    store.read = Mock(wraps=store.read)
    assert history.record(REPO, 3) == {"number": 3}
    assert all("org=a/repo=b/" in call.args[0] for call in store.read.call_args_list)
    store.read.reset_mock()
    with pytest.raises(ValueError):
        history.record("a/c", 3)
    with pytest.raises(ValueError):
        pr_count(history, "a/c")
    store.read.assert_not_called()
    store.write(INDEX + "3.json", b"2024", "application/json")
    store.write(PREFIX + "year=2024/3.json", b'{"number":4}', "application/json")
    with pytest.raises(ValueError, match="does not match"):
        history.record(REPO, 3)


@pytest.mark.parametrize("failure", [PREFIX + "year=2025/4.json", INDEX + "4.json", INDEX + "count.json"])
def test_retry_and_count_repair(tmp_path, monkeypatch, failure):
    store = FileStore(tmp_path)
    history = History(store, [REPO])
    writer = Storage.from_store(store)
    for year in (2023, 2024):
        writer.write_record("a", "b", year, 3, {"number": 3})
    assert pr_count(history, REPO) == 1
    original = store.write

    def interrupt(key, data, content_type):
        if key == failure and data != b"null":
            raise OSError("interrupted")
        original(key, data, content_type)

    with monkeypatch.context() as patch:
        patch.setattr(store, "write", interrupt)
        with pytest.raises(OSError):
            writer.write_record("a", "b", 2025, 4, {"number": 4})
    assert pr_count(history, REPO) == (1 if failure.startswith(PREFIX) else 2)
    Storage.from_store(store).write_record("a", "b", 2025, 4, {"number": 4})
    assert pr_count(history, REPO) == 2
    assert store.read(INDEX + "count.json") == b"2"
    store.write(INDEX + "count.json", b"true", "application/json")
    assert pr_count(history, REPO) == 2


def test_local_index_and_registry_change(tmp_path):
    from core.registry import KEY, RegistryHistory

    store = FileStore(tmp_path)
    writer = Storage.from_store(store)
    for n in RANKED:
        writer.write_record("a", "b", 2024, n, {"number": n})
    store.iter_keys = Mock(wraps=store.iter_keys)
    store.read = Mock(wraps=store.read)
    assert similar(store, RANKED) == RANKED
    store.iter_keys.assert_not_called()
    assert store.read.call_count <= 10

    store.write(KEY, b'{"version":1,"repos":[{"repo":"a/b","mine":false}]}', "application/json")
    records = RegistryHistory(store).records_by_number(REPO, RANKED)
    assert next(records)["number"] == RANKED[0]
    store.write(KEY, b'{"version":1,"repos":[]}', "application/json")
    store.read.reset_mock()
    with pytest.raises(ValueError, match="outside REPOS"):
        next(records)
    store.read.assert_called_once_with(KEY)


def test_new_lease_reloads_numbers(tmp_path):
    store = FileStore(tmp_path)
    first = Storage.from_store(store)
    first.write_record("a", "b", 2024, 3, {"number": 3})
    Storage.from_store(store).write_record("a", "b", 2024, 4, {"number": 4})
    first.read_checkpoint("a", "b")
    first.write_record("a", "b", 2024, 5, {"number": 5})
    assert pr_count(History(store, [REPO]), REPO) == 3
