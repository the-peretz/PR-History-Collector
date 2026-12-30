import json

import pytest

import knowledge_base as kb
from core.history import History
from knowledge_base import postgres
from knowledge_base.__main__ import main
from providers.storage.filesystem import FileStore


@pytest.fixture
def history(monkeypatch, tmp_path):
    for key in ("VECTOR_PROVIDER", "KB_ID", "KB_DATA_SOURCE_ID", "S3_BUCKET"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPOS", "org/widgets,other/widgets")
    history = History(FileStore(tmp_path), ["org/widgets"])
    for org in ("org", "other"):
        history.store.write(
            f"prs/org={org}/repo=widgets/year=2025/1.json",
            json.dumps({"number": 1, "body": "token=hidden\n" + "a" * 6000}).encode(),
            "application/json",
        )
    return history


def test_disabled(history, monkeypatch, mocker):
    factory = mocker.patch("providers.ai.embedder_from_env")
    with pytest.raises(RuntimeError, match="disabled"):
        kb.search(history, "org/widgets", "query", 1)
    monkeypatch.setenv("VECTOR_PROVIDER", "pgvector")
    for args in (
        ("other/widgets", "query", 1),
        ("org/widgets", "", 1),
        ("org/widgets", "a" * 4097, 1),
        ("org/widgets", "query", True),
        ("org/widgets", "query", 21),
    ):
        with pytest.raises(ValueError):
            kb.search(history, *args)
    factory.assert_not_called()


def test_bedrock(history, monkeypatch, mocker):
    monkeypatch.delenv("DATA_DIR")
    for key, value in dict(
        STORAGE_PROVIDER="s3",
        INGESTION_PROVIDER="bedrock",
        S3_BUCKET="lake",
        KB_ID="kb",
        KB_DATA_SOURCE_ID="ds",
        VECTOR_PROVIDER="bedrock",
    ).items():
        monkeypatch.setenv(key, value)
    client = mocker.patch("knowledge_base.aws_client").return_value
    uri = "s3://lake/kb/org=org/repo=widgets/year=2025/1.md"
    hit = {
        "metadata": {"org": "org", "repo": "widgets", "pr_number": 1.0, "year": 2025},
        "content": {"text": "token=hidden"},
        "score": 0.7,
        "location": {"type": "S3", "s3Location": {"uri": uri}},
    }
    client.retrieve.return_value = {"retrievalResults": [hit, hit]}
    search = kb.search_from_env(history)
    assert search("ORG/widgets", "token=hidden", 1) == [
        dict(repo="org/widgets", pr_number=1, text="token=***REDACTED***", score=0.7)
    ]
    request = client.retrieve.call_args.kwargs
    assert "hidden" not in str(request)
    assert request["retrievalConfiguration"]["vectorSearchConfiguration"] == {
        "numberOfResults": 100,
        "filter": {
            "andAll": [{"equals": {"key": "org", "value": "org"}}, {"equals": {"key": "repo", "value": "widgets"}}]
        },
    }
    for invalid in (uri.replace("=", "%253D"), uri.replace("=org", "%3Dother"), uri.replace("lake", "else")):
        hit["location"]["s3Location"]["uri"] = invalid
        with pytest.raises(RuntimeError):
            search("org/widgets", "query")
    hit["location"]["s3Location"]["uri"] = uri.replace("=", "%3D")
    assert search("org/widgets", "query", 1)[0]["pr_number"] == 1
    for change in (
        dict(org="other"),
        dict(repo="else"),
        dict(pr_number=True),
        dict(year=2024),
        dict(pr_number=2),
        {"x-amz-bedrock-kb-source-uri": "s3://else/1.md"},
    ):
        client.retrieve.return_value = {"retrievalResults": [dict(hit, metadata=hit["metadata"] | change)]}
        with pytest.raises(RuntimeError):
            search("org/widgets", "query")

    def chunk(number, score, text="text"):
        location = {"type": "S3", "s3Location": {"uri": uri.replace("1.md", f"{number}.md")}}
        meta = hit["metadata"] | {"pr_number": number}
        return dict(hit, metadata=meta, location=location, score=score, content={"text": text})

    # One PR with many strong chunks must not crowd out PRs with one chunk each.
    crowd = [chunk(1, 0.9, "weaker")] + [chunk(1, 0.95, "best")] + [chunk(1, 0.9)] * 30
    client.retrieve.return_value = {"retrievalResults": crowd + [chunk(2, 0.5), chunk(3, 0.7), chunk(4, 0.6)]}
    found = search("org/widgets", "query", 3)
    assert [(h["pr_number"], h["score"]) for h in found] == [(1, 0.95), (3, 0.7), (4, 0.6)]
    assert found[0]["text"] == "best"
    # A repeated or cut hit still needs valid provenance.
    for extra in (chunk(1, 0.1), chunk(9, 0.1)):
        extra["metadata"]["org"] = "other"
        client.retrieve.return_value = {"retrievalResults": crowd + [chunk(2, 0.5), extra]}
        with pytest.raises(RuntimeError):
            search("org/widgets", "query", 1)


@pytest.fixture
def pg(monkeypatch, mocker):
    for key, value in dict(
        VECTOR_PROVIDER="pgvector",
        PGVECTOR_DSN="unused",
        EMBEDDING_DIMENSIONS="2",
        EMBEDDING_PROVIDER="ollama",
        EMBEDDING_MODEL="sample",
    ).items():
        monkeypatch.setenv(key, value)
    factory = mocker.patch("providers.ai.embedder_from_env")
    factory.return_value.embed.return_value = [1, 0]
    return factory


def test_retry_after_restart(history, pg, mocker):
    def status(org):
        return json.loads(history.store.read(f"_index/{org}/widgets.json"))["status"]

    replace = mocker.patch.object(postgres.Index, "replace", side_effect=RuntimeError)
    with pytest.raises(SystemExit):
        main([])
    assert (status("org"), status("other")) == ("failed", "pending")
    replace.side_effect = None
    main(["--retry"])
    assert (status("org"), status("other")) == ("completed", "completed")
    assert replace.call_count == 3
    assert pg.call_count == 2
    main(["--retry"])
    assert replace.call_count == 3


@pytest.mark.parametrize("vector", [[0, 0], [1], [True, 1], [float("nan"), 1], [1, float("inf")], [1e-60, 0]])
def test_invalid_vector(history, pg, vector):
    pg.return_value.embed.return_value = vector
    with pytest.raises(ValueError, match="vector"):
        postgres.Index().vector("query")


def test_pg_search(history, pg, mocker):
    lookup = mocker.patch.object(postgres.Index, "lookup", return_value=[("org/widgets", 1, "text", 0.25)])
    search = kb.search_from_env(history)
    assert search("org/widgets", "token=hidden") == [dict(repo="org/widgets", pr_number=1, text="text", score=0.25)]
    lookup.assert_called_once_with("org/widgets", "token=***REDACTED***", 5)
    for row in (
        ("other/widgets", 1, "text", 0.5),
        ("org/widgets", True, "text", 0.2),
        ("org/widgets", 1, "x", float("nan")),
    ):
        lookup.return_value = [row]
        with pytest.raises(RuntimeError):
            search("org/widgets", "query")
    pg.assert_called_once()


def test_transaction_and_chunks(history, pg, mocker):
    db = mocker.patch.object(postgres, "connect").return_value.__enter__.return_value
    mocker.patch.object(postgres.Index, "check")
    db.execute.return_value.fetchone.return_value = None
    cursor = db.cursor.return_value.__enter__.return_value
    cursor.executemany.side_effect = RuntimeError
    with pytest.raises(RuntimeError):
        postgres.Index().replace("org/widgets", history.record("org/widgets", 1))
    texts = [call.args[0] for call in pg.return_value.embed.call_args_list]
    assert len(texts) > 1 and all(len(t) <= 2000 and "hidden" not in t for t in texts)
    assert any("DELETE" in call.args[0] for call in db.execute.call_args_list)
    assert db.transaction.return_value.__exit__.call_args.args[0] is RuntimeError


def test_unchanged_document_and_mismatched_model(history, pg, mocker):
    db = mocker.patch.object(postgres, "connect").return_value.__enter__.return_value
    index = postgres.Index()
    db.execute.return_value.fetchone.return_value = ("different model",)
    with pytest.raises(RuntimeError, match="mismatch"):
        index.lookup("org/widgets", "query", 1)
    pg.return_value.embed.assert_not_called()
    db.execute.return_value.fetchone.side_effect = [(index.identity,), None]
    index.replace("org/widgets", history.record("org/widgets", 1))
    rows = db.cursor.return_value.__enter__.return_value.executemany.call_args.args[1]
    digest = rows[0][3]
    pg.return_value.embed.reset_mock()
    db.execute.return_value.fetchone.side_effect = [(index.identity,), (digest,)]
    index.replace("org/widgets", history.record("org/widgets", 1))
    pg.return_value.embed.assert_not_called()


def test_schedule_unlocked_repos_before_stopping(history, pg):
    with history.store.lease("org", "widgets", "unit") as acquired:
        assert acquired
        with pytest.raises(SystemExit):
            main([])
    pg.assert_not_called()
    assert json.loads(history.store.read("_index/other/widgets.json")) == {"status": "pending"}
