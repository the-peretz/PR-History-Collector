import json

import pytest

from conftest import RecordingS3
from collector.storage import Storage


def test_write_record_writes_archive_and_kb_in_order():
    s3 = RecordingS3()
    st = Storage("pr-lake", s3)
    assert st.write_record("acme", "web", 2025, 42, {"number": 42, "title": "t"}) is None
    assert [p["Key"] for p in s3.puts] == [
        "_index/archive/org=acme/repo=web/count.json",
        "prs/org=acme/repo=web/year=2025/42.json",
        "_index/archive/org=acme/repo=web/42.json",
        "_index/archive/org=acme/repo=web/count.json",
        "kb/org=acme/repo=web/year=2025/42.md.metadata.json",
        "kb/org=acme/repo=web/year=2025/42.md",
    ]
    assert json.loads(s3.puts[1]["Body"]) == {"number": 42, "title": "t"}
    assert json.loads(s3.puts[4]["Body"]) == {
        "metadataAttributes": {"org": "acme", "repo": "web", "year": 2025, "pr_number": 42}
    }
    assert s3.puts[5]["Body"].decode("utf-8").startswith("# PR #42: t\n")
    assert s3.puts[5]["ContentType"] == "text/markdown; charset=utf-8"
    assert not any(k.startswith("prs/") and k.endswith(".metadata.json") for k in s3.objects)


def test_render_failure_writes_no_object():
    s3 = RecordingS3()
    record = {"number": 42, "title": "t", "labels": [None]}  # labels with None make the renderer raise TypeError
    with pytest.raises(TypeError):
        Storage("pr-lake", s3).write_record("acme", "web", 2025, 42, record)
    assert s3.puts == []


def test_write_record_lowercases_org_and_repo():
    s3 = RecordingS3()
    Storage("pr-lake", s3).write_record("Acme", "Web", 2025, 1, {"number": 1})
    assert all("org=acme/repo=web/" in p["Key"] for p in s3.puts)
    assert json.loads(s3.puts[4]["Body"])["metadataAttributes"]["org"] == "acme"


def test_checkpoint_roundtrip(s3):
    st = Storage("pr-lake", s3)
    keys = ("resume_cursor", "watermark", "resume_since", "backfill_cursor", "covered_since")
    keys += ("backfill_head", "backfill_floor")
    assert st.read_checkpoint("acme", "web") == dict.fromkeys(keys)
    st.write_checkpoint("acme", "web", "CURSOR1", "2026-01-01T00:00:00Z")
    ckpt = st.read_checkpoint("acme", "web")
    assert ckpt["resume_cursor"] == "CURSOR1"
    assert ckpt["watermark"] == "2026-01-01T00:00:00Z"


def test_checkpoint_key_lowercases_org_and_repo(s3):
    st = Storage("pr-lake", s3)
    assert st._ckpt_key("Acme", "Web") == "_checkpoints/acme/web.json"
    st.write_checkpoint("Acme", "Web", "CURSOR2", None)
    assert list(s3.objects) == ["_checkpoints/acme/web.json"]
