import json

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException

from portal.jobs import enqueue
from portal.kubernetes import KubernetesRunner
from portal.settings import environment, settings
from portal.state import State


@pytest.fixture
def cluster(monkeypatch, tmp_path):
    monkeypatch.setenv("PORTAL_STATE_DIR", str(tmp_path))
    for key, value in dict(
        JOB_NAMESPACE="history",
        JOB_IMAGE="registry.example/app:v1",
        JOB_SERVICE_ACCOUNT="demo-worker",
        JOB_SECRET="credentials",
        JOB_SECRET_KEYS="PGVECTOR_DSN,GITHUB_PRIVATE_KEY_PEM,OPENAI_API_KEY",
        PORTAL_RUNNER="kubernetes",
        STORAGE_PROVIDER="s3",
        S3_BUCKET="history",
        AWS_REGION="eu-west-1",
        GITHUB_APP_ID="12",
        GITHUB_INSTALLATION_ID="34",
        AI_PROVIDER="openai",
        AI_MODEL="custom",
        OPENAI_BASE_URL="https://example.org/v1",
        AI_BUDGET_USD="1",
        AI_INPUT_USD_PER_MILLION="1",
        AI_OUTPUT_USD_PER_MILLION="2",
        AI_TIMEOUT_SECONDS="900",
        PORTAL_BOOTSTRAP_SECRET="sensitive",
        AWS_ROLE_ARN="sensitive",
    ).items():
        monkeypatch.setenv(key, value)
    responses = []
    requests = []

    def request(self, method, path, **kwargs):
        requests.append((method, path, kwargs))
        return responses.pop(0)

    monkeypatch.setattr(KubernetesRunner, "request", request)
    return requests, responses


def submit(state, runner):
    with state.connect() as db:
        config = settings(db)
    assert not config["missing"]["mine"]
    env = environment("mine", "org/name", config)
    enqueue(state, BackgroundTasks(), runner, "mine", "org/name", env)


def test_launch_and_restart(cluster):
    requests, responses = cluster
    responses.append(httpx.Response(201))
    runner = KubernetesRunner()
    submit(State(), runner)
    method, path, args = requests[0]
    assert (method, path) == ("POST", "/apis/batch/v1/namespaces/history/jobs")
    spec = args["json"]["spec"]
    assert spec["activeDeadlineSeconds"] == 3600 and spec["backoffLimit"] == 0
    (rule,) = spec["podFailurePolicy"]["rules"]
    assert rule["action"] == "FailJob" and rule["onExitCodes"]["values"] == [124]
    pod = spec["template"]["spec"]
    assert pod["serviceAccountName"] == "demo-worker" and not pod["automountServiceAccountToken"]
    (container,) = pod["containers"]
    assert container["command"] == ["python", "-I", "-m", "portal.worker", "rules_miner", "mine", "--repo", "org/name"]
    env = {item["name"]: item for item in container["env"]}
    assert env["OPENAI_API_KEY"]["valueFrom"]["secretKeyRef"] == dict(name="credentials", key="OPENAI_API_KEY")
    assert env["AI_MODEL"]["value"] == "custom" and env["S3_BUCKET"]["value"] == "history"
    assert env["AI_TIMEOUT_SECONDS"]["value"] == "900"
    for forbidden in ["sensitive", "AWS_SECRET", "GITHUB_", "PGVECTOR", "PORTAL_", "AWS_ROLE"]:
        assert forbidden not in json.dumps(spec)
    state = State()
    responses.append(httpx.Response(503, text="sensitive"))
    with pytest.raises(HTTPException) as exc:
        submit(state, runner)
    assert exc.value.status_code == 409
    responses.append(httpx.Response(200, json={"status": {"conditions": [{"type": "Complete", "status": "True"}]}}))
    runner.reconcile(state)
    assert requests[-1][1] == path + "/" + args["json"]["metadata"]["name"]
    with state.connect() as db:
        assert db.execute("select status from runs").fetchone()[0] == "succeeded"


@pytest.mark.parametrize("status", [httpx.Response(200, json={"status": {"active": 1}}), httpx.Response(503)])
def test_overdue_job_retains_slot_until_confirmed_absent(cluster, status):
    requests, responses = cluster
    responses.extend([httpx.Response(201), status, httpx.Response(404)])
    runner = KubernetesRunner()
    state = State()
    submit(state, runner)
    with state.connect() as db:
        db.execute("update runs set started=1")
    with pytest.raises(HTTPException) as exc:
        submit(state, runner)
    assert exc.value.status_code == 409
    assert [request[0] for request in requests] == ["POST", "GET"]
    with state.connect() as db:
        row = db.execute("select * from runs").fetchone()
        assert row["status"] == "running" and row["finished"] is None
    runner.reconcile(state)
    with state.connect() as db:
        assert db.execute("select status from runs").fetchone()[0] == "failed"


def test_scope_and_validation(cluster, monkeypatch):
    runner = KubernetesRunner()
    env = dict(GITHUB_PRIVATE_KEY_PEM="sensitive", PORTAL_AUTH="sensitive", STORAGE_PROVIDER="s3", S3_BUCKET="history")
    job = runner.job("demo", "backfill", "org/name", env)
    container = job["spec"]["template"]["spec"]["containers"][0]
    assert {"name": "COLLECTOR_PORTAL_JOB", "value": "1"} in container["env"]
    assert "sensitive" not in json.dumps(job)
    assert "GITHUB_PRIVATE_KEY_PEM" in json.dumps(job)
    for action, repo in [("exec", "org/name"), ("mine", "../x")]:
        with pytest.raises(ValueError):
            runner.job("demo", action, repo, env)
    monkeypatch.setenv("JOB_NAMESPACE", "../bad")
    with pytest.raises(ValueError):
        KubernetesRunner()


def test_failed_submission_and_deadline_no_details(cluster):
    requests, responses = cluster
    state = State()
    runner = KubernetesRunner()
    responses.extend(
        [
            httpx.Response(403, text="sensitive"),
            httpx.Response(201),
            httpx.Response(
                200,
                json={
                    "status": {
                        "conditions": [
                            {"status": "True", "type": "Failed", "reason": "DeadlineExceeded", "message": "sensitive"}
                        ]
                    }
                },
            ),
        ]
    )
    submit(state, runner)
    submit(state, runner)
    runner.reconcile(state)
    with state.connect() as db:
        rows = db.execute("select status, message from runs order by id").fetchall()
        assert [row["status"] for row in rows] == ["failed", "failed"]
        assert all("sensitive" not in row["message"] for row in rows)
        assert "time" in rows[1]["message"]


def test_filesystem_job(cluster, monkeypatch):
    monkeypatch.setenv("JOB_HISTORY_CLAIM", "demo-history")
    runner = KubernetesRunner()
    job = runner.job("demo", "retry-index", "org/name", {"EMBEDDING_PROVIDER": "bedrock"})
    spec = job["spec"]["template"]["spec"]
    assert spec["volumes"][0]["persistentVolumeClaim"]["claimName"] == "demo-history"
    assert spec["securityContext"]["fsGroupChangePolicy"] == "OnRootMismatch"
    assert "PGVECTOR_DSN" in str(spec) and "OPENAI_API_KEY" not in str(spec)
    assert "portal" not in str(spec["volumes"])


def test_gateway_job_uses_only_its_secret(cluster, monkeypatch):
    monkeypatch.setenv("JOB_SECRET_KEYS", "GATEWAY_API_KEY,OPENAI_API_KEY")
    monkeypatch.setenv("AI_PROVIDER", "gateway")
    monkeypatch.setenv("GATEWAY_BASE_URL", "https://gateway.example.org/v1")
    requests, responses = cluster
    responses.append(httpx.Response(201))
    submit(State(), KubernetesRunner())
    pod = requests[0][2]["json"]["spec"]["template"]["spec"]
    env = {item["name"]: item for item in pod["containers"][0]["env"]}
    assert env["GATEWAY_API_KEY"]["valueFrom"]["secretKeyRef"] == dict(name="credentials", key="GATEWAY_API_KEY")
    assert env["GATEWAY_BASE_URL"]["value"] == "https://gateway.example.org/v1"
    assert "OPENAI_API_KEY" not in env and "OPENAI_BASE_URL" not in env


@pytest.mark.parametrize("replace", [True, False])
def test_backfill_activation(cluster, replace):
    _, responses = cluster
    state = State()
    runner = KubernetesRunner()
    sql = "insert into repos(repo, mine, selected, state) values ('org/name',0,1,'pending_backfill')"
    with state.connect() as db:
        db.execute(sql)
        env = environment("backfill", "org/name", settings(db))
    responses.append(httpx.Response(201))
    enqueue(state, BackgroundTasks(), runner, "backfill", "org/name", env)
    if replace:
        with state.connect() as db:
            db.execute("delete from repos")
            db.execute(sql)
    responses.append(httpx.Response(200, json={"status": {"conditions": [{"type": "Complete", "status": "True"}]}}))
    runner.reconcile(State())
    with state.connect() as db:
        assert db.execute("select state from repos").fetchone()[0] == ("pending_backfill" if replace else "active")


@pytest.mark.parametrize("action", ["collect", "backfill", "mine", "retry-mine", "index", "retry-index"])
def test_worker_ci_marker_is_operator_only(cluster, monkeypatch, action):
    from portal.settings import save

    key = "LEGACY_CI_FIX_MARKER_PREFIX"
    marker = "<!-- old-build v"
    monkeypatch.setenv(key, marker)
    with State().connect() as db:
        with pytest.raises(HTTPException) as exc:
            save(db, {key: "override"})
        assert exc.value.status_code == 422
        config = settings(db)
    assert key not in config["values"]
    env = environment(action, "org/name", config)
    job = KubernetesRunner().job("sample", action, "org/name", env)
    (container,) = job["spec"]["template"]["spec"]["containers"]
    assert {"name": key, "value": marker} in container["env"]
    monkeypatch.delenv("PORTAL_RUNNER")
    assert environment(action, "org/name", config)[key] == marker


@pytest.mark.parametrize("reason", ["DeadlineExceeded", "PodFailurePolicy"])
def test_time_limit_message(cluster, reason):
    _, responses = cluster
    state = State()
    runner = KubernetesRunner()
    responses.append(httpx.Response(201))
    submit(state, runner)
    condition = {"type": "Failed", "status": "True", "reason": reason}
    responses.append(httpx.Response(200, json={"status": {"conditions": [condition]}}))
    runner.reconcile(state)
    with state.connect() as db:
        assert db.execute("select message from runs").fetchone()[0] == "Job exceeded the time limit"
