import json
import os
import secrets
import sqlite3
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from fastapi.testclient import TestClient

from core.history import History
from portal.api import create_app
from portal.jobs import local_runner
from rules_miner.clusterer import cluster_rules
from rules_miner.rules_store import locked, write_candidate

REPO = "example/widgets"
RULES = "/api/repos/" + REPO + "/rules"


@pytest.fixture
def state(monkeypatch, tmp_path):
    import pytest_socket

    pytest_socket.enable_socket()
    pytest_socket.disable_socket(allow_unix_socket=True)
    for name in os.environ.copy():
        if name.startswith(
            (
                "OIDC_",
                "PORTAL_",
                "GITHUB_",
                "AI_",
                "OPENAI_",
                "GATEWAY_",
                "OLLAMA_",
                "EMBEDDING_",
                "PGVECTOR_",
                "KB_",
                "S3_",
            )
        ):
            monkeypatch.delenv(name)
    monkeypatch.setenv("PORTAL_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    return tmp_path


def bootstrap(client, state):
    credentials = dict(username="operator", password=secrets.token_urlsafe())
    body = dict(**credentials, secret=(state / "bootstrap.secret").read_text().strip())
    res = client.post("/api/bootstrap", json=body)
    assert res.json()["role"] == "admin"
    assert client.post("/api/bootstrap", json=body).status_code == 409
    assert client.post("/api/repos", json=dict(repo=REPO)).status_code == 403
    client.headers["X-CSRF-Token"] = res.json()["csrf"]
    assert client.post("/api/repos", json=dict(repo=REPO)).is_success
    return credentials


def test_local(state):
    with TestClient(create_app()) as client:
        assert client.get("/healthz").is_success
        assert client.get("/api/repos").status_code == 401
        assert client.get("/api/session").json()["bootstrap"]
        assert (state / "bootstrap.secret").stat().st_mode & 0o077 == 0
        assert (
            client.post("/api/bootstrap", json=dict(username="a", password="x" * 13, secret="bad")).status_code == 403
        )
        creds = bootstrap(client, state)
        assert not (state / "bootstrap.secret").exists()
        assert creds["password"].encode() not in (state / "portal.db").read_bytes()
        assert client.post("/api/logout").is_success
        assert client.get("/api/repos").status_code == 401
    with TestClient(create_app()) as client:
        assert client.post("/api/login", json=creds).is_success
        assert client.get("/api/repos").json() == [dict(repo=REPO, mine=False, selected=True, state="active")]
        with sqlite3.connect(state / "portal.db") as db:
            db.execute("UPDATE sessions SET expires=0")
        assert client.get("/api/repos").status_code == 401


def test_settings_jobs(state, monkeypatch, test_private_key):
    calls = []

    def worker(action, repo, env):
        calls.append((action, repo, env))
        raise RuntimeError(test_private_key)

    path = state / "key"
    path.write_text(test_private_key)
    monkeypatch.setenv("GITHUB_PRIVATE_KEY_PEM_FILE", str(path))
    with TestClient(create_app(worker)) as c:
        bootstrap(c, state)
        assert "GITHUB_APP_ID" in c.post("/api/runs", json=dict(repo=REPO, action="collect")).text
        for key in ["GITHUB_PRIVATE_KEY_PEM", "OPENAI_BASE_URL", "DATA_DIR", "S3_ENDPOINT_URL"]:
            res = c.put("/api/settings", json={key: test_private_key})
            assert res.status_code == 422 and "PRIVATE KEY" not in res.text
        res = c.put("/api/settings", json=dict(GITHUB_APP_ID="15", GITHUB_INSTALLATION_ID="21"))
        assert res.is_success and "PRIVATE KEY" not in res.text
        assert c.post("/api/runs", json=dict(repo=REPO, action="backfill")).status_code == 202
        assert c.post("/api/runs", json=dict(repo=REPO, action="shell")).status_code == 422
        assert c.post("/api/runs", json=dict(repo=REPO, action="mine")).status_code == 409
    assert calls[0][:2] == ("backfill", REPO)
    assert calls[0][2]["GITHUB_PRIVATE_KEY_PEM"] == test_private_key.strip()
    assert calls[0][2]["REPOS"] == REPO and "PORTAL_STATE_DIR" not in calls[0][2]
    assert b"PRIVATE KEY" not in (state / "portal.db").read_bytes()
    with sqlite3.connect(state / "portal.db") as db:
        assert db.execute("SELECT status FROM runs").fetchone()[0] == "failed"
        db.execute("UPDATE runs SET status='running'")
    create_app()
    with sqlite3.connect(state / "portal.db") as db:
        assert db.execute("SELECT status FROM runs").fetchone()[0] == "failed"


def test_rules(state, monkeypatch):
    monkeypatch.setenv("REPOS", REPO)
    history = History.from_env()
    candidate = cluster_rules([dict(category="testing", rule="Add regression tests", pr_numbers=[1, 2, 3])])
    digest = write_candidate(history, REPO, candidate)
    with TestClient(create_app()) as c:
        bootstrap(c, state)
        assert c.get(RULES).json()["rules_hash"] == digest
        assert c.get("/api/rules").json() == [c.get(RULES).json()]
        assert c.get("/api/rules?approved_only=true").json() == []
        assert c.get("/api/rules?repo=example/hidden").status_code == 404
        assert c.post(RULES + "/approve", json=dict(rules_hash="0" * 64)).status_code == 409
        assert c.post(RULES + "/approve", json=dict(rules_hash=digest)).is_success
        assert c.get(RULES).json()["approved"]
        assert c.get("/api/rules?approved_only=true").json()[0]["rules_hash"] == digest
        assert c.delete("/api/repos/" + REPO).is_success
        assert c.get(RULES).status_code == 404


@pytest.fixture
def oidc_login(state, monkeypatch, respx_mock, test_private_key):
    issuer = "https://accounts.google.com"
    monkeypatch.setenv("OIDC_ISSUER", issuer)
    monkeypatch.setenv("OIDC_CLIENT_ID", "client")
    monkeypatch.setenv("OIDC_READER_SUBJECTS", "reader")
    monkeypatch.setenv("PORTAL_ORIGIN", "https://testserver")
    respx_mock.get(issuer + "/.well-known/openid-configuration").respond(
        json=dict(
            issuer=issuer,
            authorization_endpoint=issuer + "/authorize",
            token_endpoint=issuer + "/token",
            jwks_uri=issuer + "/keys",
        )
    )
    key = jwt.algorithms.RSAAlgorithm.prepare_key(
        jwt.algorithms.RSAAlgorithm(jwt.algorithms.RSAAlgorithm.SHA256), test_private_key
    )
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    respx_mock.get(issuer + "/keys").respond(json={"keys": [dict(public, kid="one")]})

    def login(c, *, workspace=False, **overrides):
        auth = c.get("/auth/login")
        query = parse_qs(urlsplit(auth.headers["location"]).query)
        assert query["code_challenge_method"] == ["S256"]
        assert query["scope"] == ["openid email" if workspace else "openid"]
        now = int(time.time())
        claims = dict(iss=issuer, sub="reader", aud="client", iat=now, exp=now + 60, nonce=query["nonce"][0])
        claims.update(overrides)
        token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "one"})
        respx_mock.post(issuer + "/token").respond(json={"id_token": token})
        params = dict(code="synthetic", state=query["state"][0])
        cb = c.get("/auth/callback", params=params)
        assert c.get("/auth/callback", params=params).status_code == 403
        return cb.status_code

    return login


def test_workspace(oidc_login, monkeypatch):
    monkeypatch.setenv("OIDC_GOOGLE_WORKSPACE_DOMAIN", "Example.org")
    monkeypatch.setenv("OIDC_ADMIN_EMAILS", "other@example.org, Admin@example.org")
    verified = dict(email="admin@EXAMPLE.ORG", hd="example.org", email_verified=True)
    with TestClient(create_app(), base_url="https://testserver", follow_redirects=False) as c:
        assert oidc_login(c, workspace=True) == 403
        for invalid in [
            dict(email_verified=False),
            dict(email_verified="true"),
            dict(email_verified=1),
            dict(hd=None),
            dict(hd="sub.example.org"),
            dict(hd="example.org.evil"),
            dict(email=None),
            dict(email="@example.org"),
            dict(email="admin@other.org"),
            dict(iss="https://other.org"),
            dict(nonce="wrong"),
        ]:
            assert oidc_login(c, workspace=True, **(verified | invalid)) == 403
            assert c.get("/api/session").json()["role"] is None
        assert oidc_login(c, workspace=True, **(verified | dict(email="user@example.org"))) == 303
        assert c.get("/api/session").json()["role"] == "reader"
        assert oidc_login(c, workspace=True, **verified) == 303
        session = c.get("/api/session").json()
        assert session["role"] == "admin" and session["username"] == "admin@example.org"
        cookie = c.cookies.get("portal")
    monkeypatch.delenv("OIDC_GOOGLE_WORKSPACE_DOMAIN")
    monkeypatch.delenv("OIDC_ADMIN_EMAILS")
    monkeypatch.setenv("OIDC_ADMIN_SUBJECTS", "admin@example.org")
    with TestClient(create_app(), base_url="https://testserver") as c:
        c.cookies.set("portal", cookie)
        assert c.get("/api/session").json()["role"] is None


def test_workspace_issuer(oidc_login, monkeypatch):
    monkeypatch.setenv("OIDC_GOOGLE_WORKSPACE_DOMAIN", "example.org")
    for issuer in ("", "https://accounts.google.com.evil", "https://accounts.google.com/"):
        monkeypatch.setenv("OIDC_ISSUER", issuer)
        with pytest.raises(RuntimeError):
            create_app()


def test_oidc(oidc_login):
    with TestClient(create_app(), base_url="https://testserver", follow_redirects=False) as c:
        assert oidc_login(c, sub="unknown") == 403
        assert oidc_login(c, nonce="invalid") == 403
        assert oidc_login(c) == 303
        session = c.get("/api/session").json()
        assert session["role"] == "reader"
        assert c.get("/api/audit").status_code == 403
        c.headers["X-CSRF-Token"] = session["csrf"]
        assert c.post("/api/repos", json=dict(repo=REPO)).status_code == 403
        assert c.get(RULES).status_code == 404


def begin(client):
    response = client.get("/auth/login")
    assert response.status_code == 303
    return parse_qs(urlsplit(response.headers["location"]).query)


def finish(client, issuer_token, query):
    issuer_token(query["nonce"][0])
    return client.get("/auth/callback", params=dict(code="synthetic", state=query["state"][0]))


@pytest.fixture
def sign_in(oidc_login, respx_mock, test_private_key):
    issuer = "https://accounts.google.com"

    def token(nonce):
        now = int(time.time())
        claims = dict(iss=issuer, sub="reader", aud="client", iat=now, exp=now + 60, nonce=nonce)
        signed = jwt.encode(claims, test_private_key, algorithm="RS256", headers={"kid": "one"})
        respx_mock.post(issuer + "/token").respond(json={"id_token": signed})

    with TestClient(create_app(), base_url="https://testserver", follow_redirects=False) as client:
        yield client, token


def test_sign_in_is_independent_of_other_browsers(sign_in, respx_mock):
    client, token = sign_in
    query = begin(client)
    other = TestClient(client.app, base_url="https://testserver", follow_redirects=False)
    for _ in range(300):
        other.cookies.clear()
        begin(other)
    assert finish(client, token, query).status_code == 303
    assert client.get("/api/session").json()["role"] == "reader"
    # Discovery is cached between requests.
    assert sum("openid-configuration" in str(call.request.url) for call in respx_mock.calls) == 1


def test_sign_in_cookie(sign_in):
    client, token = sign_in
    header = client.get("/auth/login").headers["set-cookie"].lower()
    assert all(flag in header for flag in ("httponly", "samesite=lax", "secure", "max-age=300"))


@pytest.mark.parametrize("case", ["tampered", "unsigned", "expired", "missing", "other state", "no parameters"])
def test_sign_in_cookie_rejected(sign_in, monkeypatch, case):
    client, token = sign_in
    if case == "expired":
        monkeypatch.setattr("portal.auth.now", lambda: int(time.time()) - 301)
    query = begin(client)
    monkeypatch.undo()
    cookie = client.cookies["oidc"]
    claims = jwt.decode(cookie, options={"verify_signature": False})
    client.cookies.clear()
    if case == "tampered":
        head, _, signature = cookie.split(".")
        body = jwt.encode(dict(claims, nonce="chosen"), "k" * 32).split(".")[1]
        client.cookies.set("oidc", ".".join((head, body, signature)), domain="testserver.local")
        query["nonce"] = ["chosen"]
    elif case == "unsigned":
        client.cookies.set("oidc", jwt.encode(claims, None, algorithm="none"), domain="testserver.local")
    elif case != "missing":
        client.cookies.set("oidc", cookie, domain="testserver.local")
    if case == "other state":
        query["state"] = ["different"]
    response = client.get("/auth/callback") if case == "no parameters" else finish(client, token, query)
    assert response.status_code == 403
    assert 'oidc=""' in response.headers["set-cookie"]
    assert client.get("/api/session").json()["role"] is None


@pytest.mark.parametrize("succeeds", [True, False])
def test_sign_in_callback_replay(sign_in, respx_mock, succeeds):
    client, token = sign_in
    query = begin(client)
    cookie = client.cookies["oidc"]
    if succeeds:
        first = finish(client, token, query)
    else:
        token("wrong")
        first = client.get("/auth/callback", params=dict(code="synthetic", state=query["state"][0]))
    assert first.status_code == (303 if succeeds else 403)
    assert 'oidc=""' in first.headers["set-cookie"] and "oidc" not in client.cookies
    exchanges = respx_mock.calls.call_count
    # Even a browser that kept a copy of the cookie cannot use it again.
    client.cookies.set("oidc", cookie, domain="testserver.local")
    assert finish(client, token, query).status_code == 403
    assert respx_mock.calls.call_count == exchanges


def test_sign_in_retry_after_failed_exchange(sign_in, respx_mock):
    client, token = sign_in
    query = begin(client)
    cookie = client.cookies["oidc"]
    respx_mock.post("https://accounts.google.com/token").respond(400)
    params = dict(code="rejected", state=query["state"][0])
    assert client.get("/auth/callback", params=params).status_code == 403
    # Nothing was issued, so no record of the attempt is kept on the server.
    assert not client.app.state.auth.used
    client.cookies.set("oidc", cookie, domain="testserver.local")
    assert finish(client, token, query).status_code == 303


def test_runner(mocker):
    run = mocker.patch("portal.jobs.subprocess.run")
    run.return_value.returncode = 0
    assert local_runner("retry-index", REPO, {}, lock_fd=42)
    assert run.call_args.args[0][-3:] == ["--retry", "--repo", REPO]
    assert run.call_args.kwargs["timeout"] > 0


def test_repos_costs_busy(state, monkeypatch):
    monkeypatch.setenv("REPOS", REPO)
    history = History.from_env()
    for n, repos in enumerate(([REPO], [REPO, "example/other"])):
        record = dict(repos=repos, cost_basis="embedding_estimate", est_cost_usd=0.5)
        history.store.write(f"_runs/{n}.json", json.dumps(record).encode(), "application/json")
    monkeypatch.setenv("INGESTION_PROVIDER", "bedrock")
    with TestClient(create_app()) as c:
        bootstrap(c, state)
        assert c.get("/api/costs").json() == {"estimated_usd": 0.5}
        body = dict(repo="example/tool", mine=True)
        assert c.post("/api/repos", json=body, headers={"Origin": "https://other.example.org"}).status_code == 403
        assert c.post("/api/repos", json=body).is_success
        assert [r["selected"] for r in c.get("/api/repos").json()] == [True, False]
        assert c.put("/api/settings", json=dict(AI_PROVIDER="ollama", AI_MODEL="example")).is_success
        with sqlite3.connect(state / "portal.db") as db:
            db.execute("INSERT INTO runs(repo,action,status) VALUES(?, 'mine','running')", (REPO,))
        assert c.post("/api/runs", json=dict(repo=body["repo"], action="mine")).status_code == 409


@pytest.mark.parametrize("code,reason", [(20, "lock"), (21, "spend")])
def test_managed_outcome_and_restart_lock(state, monkeypatch, mocker, code, reason):
    import fcntl

    monkeypatch.setenv("GITHUB_PRIVATE_KEY_PEM", secrets.token_urlsafe())
    monkeypatch.setenv("GITHUB_APP_ID", "17")
    monkeypatch.setenv("GITHUB_INSTALLATION_ID", "18")
    run = mocker.patch("portal.jobs.subprocess.run")
    run.return_value.returncode = code
    with TestClient(create_app()) as c:
        bootstrap(c, state)
        job = dict(repo=REPO, action="collect")
        with (state / "worker.lock").open("a") as surviving_worker:
            fcntl.flock(surviving_worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert c.post("/api/runs", json=job).status_code == 409
            run.assert_not_called()
        assert c.post("/api/runs", json=job).status_code == 202
        row = c.get("/api/runs").json()[0]
        assert row["status"] == "failed" and reason in row["message"]
        assert run.call_args.kwargs["pass_fds"]
        assert run.call_args.kwargs["env"]["COLLECTOR_STRICT_EXIT"] == "1"
        assert run.call_args.kwargs["env"]["COLLECTOR_PORTAL_JOB"] == "1"


@pytest.mark.parametrize("code", [124, -14])
def test_runner_reports_time_limit(mocker, code):
    mocker.patch("portal.jobs.subprocess.run").return_value.returncode = code
    with pytest.raises(subprocess.TimeoutExpired):
        local_runner("mine", REPO, {}, lock_fd=42)


def test_approval_while_repository_is_busy(state, monkeypatch):
    monkeypatch.setenv("REPOS", REPO)
    history = History.from_env()
    rules = cluster_rules([dict(category="testing", rule="Add regression tests", pr_numbers=[1, 2, 3])])
    digest = write_candidate(history, REPO, rules)
    with TestClient(create_app()) as c:
        bootstrap(c, state)
        with locked(history, REPO):
            response = c.post(RULES + "/approve", json=dict(rules_hash=digest))
        assert response.status_code == 409 and "busy" in response.json()["detail"]
        assert c.post(RULES + "/approve", json=dict(rules_hash=digest)).is_success


def test_worker_arms_own_timeout_before_running_cli(monkeypatch, mocker):
    import sys
    from portal import worker

    monkeypatch.setattr(sys, "argv", ["portal.worker", "rules_miner", "mine", "--repo", REPO])
    mocker.patch.object(worker.signal, "signal")
    alarm = mocker.patch.object(worker.signal, "alarm")
    # A real watchdog would end pytest.
    watchdog = mocker.patch.object(worker.faulthandler, "dump_traceback_later")
    execute = mocker.patch.object(worker.runpy, "run_module")
    worker.main()
    alarm.assert_called_once_with(3480)
    watchdog.assert_called_once_with(3540, exit=True)
    execute.assert_called_once_with("rules_miner", run_name="__main__", alter_sys=True)
    assert sys.argv == ["rules_miner", "mine", "--repo", REPO]


def test_operator_settings_checked_before_dispatch(state, monkeypatch, mocker):
    monkeypatch.setenv("GITHUB_PRIVATE_KEY_PEM", secrets.token_urlsafe())
    monkeypatch.setenv("GITHUB_APP_ID", "17")
    monkeypatch.setenv("GITHUB_INSTALLATION_ID", "18")
    worker = mocker.Mock()
    with TestClient(create_app(worker)) as client:
        bootstrap(client, state)
        monkeypatch.setenv("DATA_DIR", "   ")
        monkeypatch.setenv("SPEND_LIMIT_USD", "bad-value")
        missing = client.get("/api/settings").json()["missing"]
        assert missing["collect"] == ["DATA_DIR"]
        assert all("DATA_DIR" in fields for fields in missing.values())
        monkeypatch.delenv("DATA_DIR")
        monkeypatch.setenv("STORAGE_PROVIDER", "s3")
        monkeypatch.setenv("S3_BUCKET", "example")
        monkeypatch.setenv("INGESTION_PROVIDER", "bedrock")
        monkeypatch.setenv("KB_ID", " REPLACE_ME")
        monkeypatch.setenv("KB_DATA_SOURCE_ID", "  ")
        missing = client.get("/api/settings").json()["missing"]
        for action in ("collect", "backfill"):
            assert set(missing[action]) == {"KB_ID", "KB_DATA_SOURCE_ID", "SPEND_LIMIT_USD"}
            response = client.post("/api/runs", json=dict(repo=REPO, action=action))
            assert response.status_code == 422 and "bad-value" not in response.text
            assert all(name in response.text for name in missing[action])
        worker.assert_not_called()
        assert client.get("/api/runs").json() == []
        monkeypatch.setenv("KB_ID", "example")
        monkeypatch.setenv("KB_DATA_SOURCE_ID", "source")
        monkeypatch.setenv("SPEND_LIMIT_USD", "0.5")
        assert client.get("/api/settings").json()["missing"]["collect"] == []


def test_console(state):
    with TestClient(create_app()) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "default-src 'self'" in page.text
        assert 'src="/console.js"' in page.text
        assert 'href="/console.css"' in page.text
        assert client.get("/console.css").headers["content-type"].startswith("text/css")
        assert "[hidden] { display: none !important; }" in client.get("/console.css").text
        script = client.get("/console.js")
        assert script.status_code == 200
        assert "javascript" in script.headers["content-type"]
        for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "localStorage"):
            assert unsafe not in script.text
        assert "X-CSRF-Token" in script.text
        assert "textContent" in script.text
        for asset in (page.text, script.text):
            assert "all merged pull requests" in asset
            assert "ignores the history window" in asset
            assert "embedding costs" in asset
        assert client.get("/api/session").json()["bootstrap"]
        assert client.get("/api/repos").status_code == 401
        for private in ("api.py", "bootstrap.secret", "portal.db"):
            assert client.get("/" + private).status_code == 404


def test_cluster_restart_status(state, monkeypatch):
    import httpx
    from portal.kubernetes import KubernetesRunner

    for key, value in dict(
        PORTAL_RUNNER="kubernetes",
        JOB_NAMESPACE="example",
        JOB_SERVICE_ACCOUNT="demo-worker",
        JOB_IMAGE="example/worker:v1",
        JOB_SECRET="worker",
        JOB_SECRET_KEYS="GITHUB_PRIVATE_KEY_PEM",
        JOB_HISTORY_CLAIM="demo-history",
        GITHUB_APP_ID="123",
        GITHUB_INSTALLATION_ID="456",
    ).items():
        monkeypatch.setenv(key, value)
    calls = []

    def request(self, method, path, **kwargs):
        calls.append(method)
        if method == "POST":
            return httpx.Response(201)
        return httpx.Response(200, json={"status": {"conditions": [{"type": "Complete", "status": "True"}]}})

    monkeypatch.setattr(KubernetesRunner, "request", request)
    with TestClient(create_app()) as c:
        creds = bootstrap(c, state)
        assert c.post("/api/runs", json=dict(repo=REPO, action="collect")).status_code == 202
    with TestClient(create_app()) as c:
        assert calls == ["POST", "GET"]
        assert c.post("/api/login", json=creds).is_success
        assert c.get("/api/runs").json()[0]["status"] == "succeeded"


def test_reports(state, monkeypatch):
    monkeypatch.setenv("REPOS", REPO)
    store = History.from_env().store
    for name in ("1.json", "2.json", "3.json.metadata.json", "bad.json"):
        store.write("prs/org=example/repo=widgets/year=2025/" + name, b"{}", "application/json")
    record = dict(
        repos=[REPO],
        kind="mine",
        started_at="2025-04-01T01:00:00+02:00",
        status="succeeded",
        cost_basis="generation_estimate",
        est_cost_usd=1.0,
        error="private",
        counts={"ok": 5, "bad": "private"},
    )
    for key, extra in {
        "external": {},
        "shared": {"repos": [REPO, "example/hidden"]},
        "invalid": {"repos": []},
        "local": {"est_cost_usd": None},
        "unscoped": {"repos": None},
    }.items():
        store.write(f"_runs/{key}.json", json.dumps(record | extra).encode(), "application/json")
    with TestClient(create_app()) as c:
        assert c.get("/api/stored-runs").status_code == 401
        bootstrap(c, state)
        assert c.get("/api/repos?details=true").json()[0]["pr_count"] == 2
        assert c.get("/api/stored-runs/shared").status_code == 404
        assert len(c.get("/api/stored-runs").json()) == 2
        row = c.get("/api/stored-runs/external")
        assert row.json()["counts"] == {"ok": 5} and "private" not in row.text
        costs = c.get("/api/costs?breakdown=true").json()
        assert costs["by_month"] == {"2025-03": 1}
        assert costs["by_kind"] == {"mine": 1}
        assert costs["unpriced_runs"] == 1
        assert c.post("/api/repos", json=dict(repo="example/hidden")).is_success
        assert c.get("/api/costs?breakdown=true").json()["by_repo"] == {REPO: 1.5, "example/hidden": 0.5}
        assert c.delete("/api/repos/" + REPO).is_success
        assert c.get("/api/stored-runs").json() == []
        assert c.get("/api/stored-runs/external").status_code == 404


def test_verify_and_backfill(state, monkeypatch, respx_mock, test_private_key):
    monkeypatch.setenv("GITHUB_PRIVATE_KEY_PEM", test_private_key)
    respx_mock.post("https://api.github.com/app/installations/3/access_tokens").respond(
        json={"token": "example", "expires_at": "2050-01-01T00:00:00Z"}
    )
    route = respx_mock.get("https://api.github.com/installation/repositories").respond(json={"repositories": []})
    with TestClient(create_app(lambda *args: True)) as c:
        bootstrap(c, state)
        assert c.put("/api/settings", json=dict(GITHUB_APP_ID="2", GITHUB_INSTALLATION_ID="3")).is_success
        repo = "example/new"
        body = dict(repo=repo, verify=True, backfill=True, mine=True)
        assert c.post("/api/repos", json=body).status_code == 422
        assert len(c.get("/api/repos").json()) == 1
        route.respond(json={"repositories": [{"full_name": repo.upper()}]})
        result = c.post("/api/repos", json=body).json()
        identifier = result["run"]["id"]
        assert c.get(f"/api/runs/{identifier}").json()["status"] == "succeeded"
        assert c.post("/api/runs", json=dict(repo=repo, action="mine", confirm_repo=REPO)).status_code == 422
        events = c.get("/api/audit").json()
        assert [e["action"] for e in events[:3]] == ["backfill", "save repository", "update settings"]
        assert events[0]["actor"] == "operator"
        assert c.delete("/api/repos/" + repo).is_success
        assert c.get(f"/api/runs/{identifier}").status_code == 404


def test_gateway_settings_and_worker_secret(state, monkeypatch):
    calls = []
    with TestClient(create_app(lambda action, repo, env: calls.append(env) or True)) as client:
        bootstrap(client, state)
        client.post("/api/repos", json=dict(repo=REPO, mine=True))
        options = client.put(
            "/api/settings",
            json=dict(
                AI_PROVIDER="gateway",
                AI_MODEL="team/chat",
                AI_INPUT_USD_PER_MILLION="1",
                AI_OUTPUT_USD_PER_MILLION="2",
                AI_BUDGET_USD="3",
            ),
        ).json()
        assert {"GATEWAY_BASE_URL", "GATEWAY_API_KEY"} <= set(options["missing"]["mine"])
        monkeypatch.setenv("GATEWAY_BASE_URL", "https://gateway.example.org/v1")
        monkeypatch.setenv("GATEWAY_API_KEY", "gateway-test")
        monkeypatch.setenv("OPENAI_API_KEY", "unused")
        monkeypatch.setenv("AI_TIMEOUT_SECONDS", "900")
        monkeypatch.setenv("MINER_BATCH_SIZE", "5")
        monkeypatch.setenv("MIN_SUPPORT", "")  # Compose forwards a blank .env line as an empty string
        for key in ("GATEWAY_API_KEY", "GATEWAY_BASE_URL"):
            assert client.put("/api/settings", json={key: "changed"}).status_code == 422
        response = client.get("/api/settings")
        assert not response.json()["missing"]["mine"]
        assert "gateway-test" not in response.text and "gateway.example.org" not in response.text
        assert client.post("/api/runs", json=dict(repo=REPO, action="mine", confirm_repo=REPO)).status_code == 202
        assert calls[0]["GATEWAY_API_KEY"] == "gateway-test" and "OPENAI_API_KEY" not in calls[0]
        assert calls[0]["AI_TIMEOUT_SECONDS"] == "900"
        assert calls[0]["MINER_BATCH_SIZE"] == "5" and "MIN_SUPPORT" not in calls[0]


def test_registry_lifecycle(state, monkeypatch):
    monkeypatch.setenv("SHARED_REGISTRY", "true")
    monkeypatch.setenv("GITHUB_PRIVATE_KEY_PEM", "example")
    snapshot = state / "data/_config/active.json"
    outcomes = iter([False, True])
    with TestClient(create_app(lambda *args: next(outcomes))) as c:
        bootstrap(c, state)
        c.put("/api/settings", json=dict(GITHUB_APP_ID="2", GITHUB_INSTALLATION_ID="3"))
        repo = "example/a"
        body = dict(repo=repo, mine=True)
        assert c.post("/api/repos", json=dict(**body, backfill=True)).is_success
        assert c.post("/api/repos", json=body).is_success
        row = c.get("/api/repos?details=true").json()[0]
        assert row["state"] == "pending_backfill" and row["collection"]["status"] == "failed"
        assert row["rules"] == "none" and row["mining"] is None
        assert repo not in snapshot.read_text()
        assert c.post("/api/runs", json=dict(repo=repo, action="backfill")).is_success
        assert c.get("/api/repos?details=true").json()[0]["state"] == "active"
        assert json.loads(snapshot.read_text())["repos"][0] == body
        assert c.post("/api/repos", json=dict(repo=repo)).is_success
        assert json.loads(snapshot.read_text())["repos"][0]["mine"] is False
        assert c.delete("/api/repos/" + repo).is_success
        assert repo not in snapshot.read_text()


def test_registry_recovery(state, monkeypatch):
    monkeypatch.setenv("SHARED_REGISTRY", "true")
    with TestClient(create_app()) as c:
        with monkeypatch.context() as m:
            m.setattr("providers.storage.filesystem.FileStore.write", lambda *args: 1 / 0)
            bootstrap(c, state)
            assert c.get("/api/settings").json()["registry"] == "stale"
            assert c.post("/api/registry/publish").status_code == 503
        assert c.post("/api/registry/publish").is_success
        assert c.get("/api/settings").json()["registry"] == "published"


def test_registry_migration(state):
    from portal.state import State

    with sqlite3.connect(state / "portal.db") as db:
        db.execute("CREATE TABLE repos(repo TEXT PRIMARY KEY, mine INTEGER, selected INTEGER)")
        db.execute("INSERT INTO repos VALUES (?,1,1)", (REPO,))
    db.close()
    with State().connect() as db:
        assert tuple(db.execute("SELECT repo,mine,selected,state FROM repos").fetchone()) == (REPO, 1, 1, "active")


@pytest.mark.parametrize("action", [["rules_miner", "mine"], ["rules_miner", "retry"], ["collector"]])
def test_scheduled_scope(state, monkeypatch, action):
    from portal.worker import scheduled_scope

    monkeypatch.setenv("SHARED_REGISTRY", "true")
    monkeypatch.setenv("REPOS", "")
    monkeypatch.delenv("REPOS")
    with pytest.raises(ValueError):
        scheduled_scope(action)
    with TestClient(create_app()) as c:
        bootstrap(c, state)
        assert c.post("/api/repos", json=dict(repo="sample/lib", mine=True)).is_success
        assert scheduled_scope(action)
        assert os.environ["REPOS"] == ("example/widgets,sample/lib" if action == ["collector"] else "sample/lib")
        monkeypatch.setenv("REPOS", "sample/lib")
        assert scheduled_scope(action)
        assert os.environ["REPOS"] == "sample/lib"
        assert c.delete("/api/repos/sample/lib").is_success
        assert not scheduled_scope(action)


@pytest.mark.parametrize("action,kind,field", [("collect", "collect", "collection"), ("retry-mine", "mine", "mining")])
def test_interrupted_worker_status(state, monkeypatch, action, kind, field):
    monkeypatch.setenv("REPOS", REPO)
    store = History.from_env().store
    with TestClient(create_app()) as client:
        bootstrap(client, state)
        with sqlite3.connect(state / "portal.db") as db:
            db.execute(
                "INSERT INTO runs(repo,action,status,started,finished) VALUES(?,?,'failed',100,110)",
                (REPO, action),
            )
        db.close()
        record = dict(repos=[REPO], kind=kind, started_at="1970-01-01T00:01:45.123Z", status="running")
        store.write("_runs/worker.json", json.dumps(record).encode(), "application/json")

        def latest():
            return client.get("/api/repos?details=true").json()[0][field]["status"]

        assert latest() == "failed"
        record.update(started_at="1970-01-01T00:02:00Z")
        store.write("_runs/external.json", json.dumps(record).encode(), "application/json")
        assert latest() == "running"


def test_worker_identity_distinguishes_concurrent_external_job(state, monkeypatch):
    monkeypatch.setenv("REPOS", REPO)
    monkeypatch.setenv("GITHUB_PRIVATE_KEY_PEM", "example")
    store = History.from_env().store
    record = dict(repos=[REPO], kind="collect", started_at="2030-01-01T00:00:01Z", status="running")

    def worker(action, repo, env):
        data = dict(record, job_name=env["JOB_NAME"], trigger=env["TRIGGER"])
        store.write("_runs/worker.json", json.dumps(data).encode(), "application/json")
        return False

    with TestClient(create_app(worker)) as client:
        bootstrap(client, state)
        client.put("/api/settings", json=dict(GITHUB_APP_ID="2", GITHUB_INSTALLATION_ID="3"))
        assert client.post("/api/runs", json=dict(repo=REPO, action="collect")).is_success
        assert client.get("/api/repos?details=true").json()[0]["collection"]["status"] == "failed"
        store.write("_runs/external.json", json.dumps(record).encode(), "application/json")
        assert client.get("/api/repos?details=true").json()[0]["collection"]["status"] == "running"
