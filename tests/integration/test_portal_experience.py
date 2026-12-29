from unittest.mock import Mock

import boto3
import httpx
from fastapi.testclient import TestClient

from core.history import History
from portal.api import create_app
from rules_miner.clusterer import cluster_rules
from rules_miner.rules_store import write_candidate
import test_portal_api as portal_tests
from test_portal_api import REPO, RULES, bootstrap

state = portal_tests.state


def test_exports_require_current_approval(state, monkeypatch):
    monkeypatch.setenv("REPOS", REPO)
    history = History.from_env()
    doc = cluster_rules([dict(category="testing", rule="Add regression tests", pr_numbers=[1, 2, 3])])
    digest = write_candidate(history, REPO, doc)
    with TestClient(create_app()) as client:
        path = RULES + "/export/agents?rules_hash=" + digest
        assert client.get(path).status_code == 401
        bootstrap(client, state)
        assert client.get(path).status_code == 409
        assert client.post(RULES + "/approve", json={"rules_hash": digest}).is_success
        for target, name in [("agents", "AGENTS.md"), ("claude", "CLAUDE.md"), ("cursor", "review.mdc")]:
            result = client.get(path.replace("agents", target))
            assert result.is_success
            assert name in result.headers["content-disposition"]
            assert "Add regression tests" in result.text and "#1" in result.text
        assert client.get(path.replace(digest, "0" * 64)).status_code == 409
        assert client.get(path.replace(REPO, "demo/other")).status_code == 404
        history.store.write("rules/org=example/repo=widgets/approval.sha256", b"bad", "text/plain")
        assert client.get(path).status_code == 409


def test_probe(state, monkeypatch):
    with TestClient(create_app()) as client:
        url = "/api/probes/gateway"
        assert client.post(url).status_code == 401
        bootstrap(client, state)
        assert client.post(url, headers={"X-CSRF-Token": ""}).status_code == 403
        assert client.post(url).status_code == 422
        monkeypatch.setenv("GATEWAY_BASE_URL", "https://gateway.example.org/v1")
        send = Mock(return_value=httpx.Response(302, headers={"Location": "https://other.example.org"}))
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
        monkeypatch.delenv("GATEWAY_API_KEY", raising=False)
        monkeypatch.delenv("GATEWAY_API_KEY_FILE", raising=False)
        missing = client.post(url)
        assert missing.status_code == 422 and "GATEWAY_API_KEY" in missing.json()["detail"]
        send.assert_not_called()
        monkeypatch.setenv("GATEWAY_API_KEY", "example-only")
        assert client.post(url).status_code == 502
        send.assert_called_once()
        assert str(send.call_args.args[0].url) == "https://gateway.example.org/v1/models"
        send.return_value = httpx.Response(200)
        assert client.post(url).is_success
        assert client.post("/api/probes/other").status_code == 404
        monkeypatch.setenv("AWS_REGION", "us-east-1")
        aws = Mock()
        monkeypatch.setattr(boto3, "client", aws)
        assert client.post("/api/probes/bedrock").is_success
        aws.return_value.list_foundation_models.assert_called_once()
        aws.return_value.list_foundation_models.side_effect = RuntimeError("sensitive-body")
        result = client.post("/api/probes/bedrock")
        assert result.status_code == 502 and "sensitive-body" not in result.text
        monkeypatch.setenv("PORTAL_RUNNER", "kubernetes")
        assert client.post(url).status_code == 409


def test_progress_is_scoped_to_the_running_portal_job(state, monkeypatch):
    import sqlite3

    from collector.progress import publish

    monkeypatch.setenv("REPOS", REPO)
    job = "history-" + "f" * 32
    monkeypatch.setenv("JOB_NAME", job)
    monkeypatch.setenv("TRIGGER", "portal")
    with TestClient(create_app()) as client:
        bootstrap(client, state)
        with sqlite3.connect(state / "portal.db") as db:
            db.execute(
                "INSERT INTO runs(repo,action,status,started,job_name) VALUES(?, 'backfill','running',100,?)",
                (REPO, job),
            )
        store = History.from_env().store
        publish(store, "example/other", 7, 4, 30)
        assert "progress" not in client.get("/api/runs").json()[0]
        publish(store, REPO, 7, 4, 30)
        progress = client.get("/api/runs").json()[0]["progress"]
        assert (progress["scanned"], progress["saved"], progress["total"]) == (7, 4, 30)
        with sqlite3.connect(state / "portal.db") as db:
            db.execute("UPDATE runs SET status='succeeded'")
            db.execute("UPDATE sessions SET role='reader'")
        assert "progress" not in client.get("/api/runs").json()[0]
        assert client.post("/api/probes/gateway").status_code == 403
