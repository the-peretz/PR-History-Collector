import datetime as dt
import json
import logging
import os
import signal
import subprocess
import sys
import traceback
import types
from pathlib import Path

import pytest

import collector.__main__ as entry
from collector.config import Config, ConfigError
from collector.records import build_record, estimate_embedding_tokens
from collector.redact import redact
from collector.repo_config import REPOS_CONFIG_KEY
from collector.run_lock import LOCK_KEY
from collector.spend_state import SPEND_STATE_KEY, SpendState

SRC_DIR = Path(__file__).resolve().parents[2] / "src"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


class Conflict(Exception):
    pass


class FakeCW:
    def __init__(self, fail=False):
        self.calls: list[dict] = []
        self.fail = fail

    @property
    def metrics(self) -> dict:
        merged: dict = {}
        for call in self.calls:
            merged.update(call)
        return merged

    def put_metric_data(self, Namespace, MetricData):
        assert Namespace == "PRCollector"
        if self.fail:
            raise RuntimeError("cloudwatch down")
        self.calls.append({m["MetricName"]: m["Value"] for m in MetricData})


class FakeAgent:
    exceptions = types.SimpleNamespace(ConflictException=Conflict)

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def start_ingestion_job(self, knowledgeBaseId, dataSourceId, clientToken):
        self.calls.append((knowledgeBaseId, dataSourceId))
        return {"ingestionJob": {"ingestionJobId": "job-1"}}


class CapturingRun:
    """Stands in for collector.run and records the guard it was handed, as it was at call time."""

    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, cfg, gh, storage, guard, cw, agent, redact_fn, now_iso, *, spend_state):
        self.calls.append({"tokens_at_start": guard.tokens, "spend_state": spend_state, "cw": cw})
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture
def process_globals(monkeypatch):
    """Keep main() from touching the real SIGTERM disposition or the root logger during tests."""
    handlers: dict = {}
    logging_calls: list[dict] = []
    monkeypatch.setattr(signal, "signal", lambda sig, handler: handlers.__setitem__(sig, handler) or signal.SIG_DFL)
    monkeypatch.setattr(signal, "getsignal", lambda sig: handlers.get(sig, signal.SIG_DFL))
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: logging_calls.append(kwargs))
    return types.SimpleNamespace(handlers=handlers, logging_calls=logging_calls)


@pytest.fixture
def wired(base_env, monkeypatch, s3, process_globals):
    cw = FakeCW()
    agent = FakeAgent()
    clients = {"s3": s3, "cloudwatch": cw, "bedrock-agent": agent}
    created: list[str] = []

    def client(name, region_name=None, config=None):
        created.append(name)
        if name in clients:
            return clients[name]
        raise RuntimeError(f"no fake client for {name}")

    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = client
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    return types.SimpleNamespace(s3=s3, cw=cw, agent=agent, created=created)


def _stored(s3, pending_tokens):
    s3.objects[SPEND_STATE_KEY] = json.dumps({"pending_tokens": pending_tokens}).encode()


def _run_patch(monkeypatch, fake_run):
    monkeypatch.setattr("collector.collector.run", fake_run)
    return fake_run


def test_module_import_does_not_import_heavy_clients():
    code = (
        "import sys, collector.__main__; "
        "heavy = [n for n in ('boto3', 'httpx', 'jwt') if n in sys.modules]; "
        "assert not heavy, heavy"
    )
    env = {**os.environ, "PYTHONPATH": str(SRC_DIR)}
    subprocess.run([sys.executable, "-c", code], check=True, env=env, timeout=30)


def test_main_exits_nonzero_when_run_failed(wired, monkeypatch):
    fake_run = _run_patch(monkeypatch, CapturingRun(result={"run_failed": True}))
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert exc.value.code == 1
    assert fake_run.calls[0]["tokens_at_start"] == 0


def test_main_returns_normally_when_run_succeeded(wired, monkeypatch):
    fake_run = _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    assert entry.main() is None
    assert len(fake_run.calls) == 1


def test_guard_is_seeded_from_a_nonzero_stored_backlog(wired, monkeypatch):
    _stored(wired.s3, 4321)
    fake_run = _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    entry.main()
    call = fake_run.calls[0]
    assert call["tokens_at_start"] == 4321
    assert isinstance(call["spend_state"], SpendState)
    assert call["spend_state"].s3 is wired.s3
    assert call["spend_state"].bucket == "pr-lake"


def test_main_builds_clients_before_run_and_summary_is_one_log_line(wired, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False, "collected": 2, "halted": False}))
    entry.main()
    assert sorted(wired.created) == ["bedrock-agent", "cloudwatch", "s3"]
    summaries = [r.getMessage() for r in caplog.records if r.getMessage().startswith("run_summary ")]
    assert len(summaries) == 1
    assert json.loads(summaries[0].removeprefix("run_summary ")) == {
        "run_failed": False,
        "collected": 2,
        "halted": False,
    }
    assert "\n" not in summaries[0]


def test_stdout_carries_exactly_one_json_summary_line(wired, monkeypatch, capsys):
    summary = {"run_failed": False, "collected": 3, "halted": False}
    _run_patch(monkeypatch, CapturingRun(result=summary))
    entry.main()
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == summary


def test_logging_is_configured_for_stdout_in_a_single_line_format(wired, monkeypatch, process_globals):
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    entry.main()
    assert len(process_globals.logging_calls) == 1
    call = process_globals.logging_calls[0]
    assert call["stream"] is sys.stdout
    assert call["level"] == logging.INFO
    assert call["format"] == LOG_FORMAT
    assert "\n" not in call["format"]


def test_sigterm_handler_is_registered_and_raises_system_exit_143(wired, monkeypatch, process_globals):
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    entry.main()
    handler = process_globals.handlers[signal.SIGTERM]
    with pytest.raises(SystemExit) as exc:
        handler(signal.SIGTERM, None)
    assert exc.value.code == 143


def test_a_sigterm_handler_installed_by_the_caller_is_kept(wired, monkeypatch, process_globals):
    def worker_stop(signum, frame):
        pass

    process_globals.handlers[signal.SIGTERM] = worker_stop
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    entry.main()
    assert process_globals.handlers[signal.SIGTERM] is worker_stop


def test_sigterm_during_collection_still_runs_the_finally_and_emits_run_failed(wired, monkeypatch, process_globals):
    class SigtermGH:
        def iter_pr_pages(self, owner, repo, cursor):
            process_globals.handlers[signal.SIGTERM](signal.SIGTERM, None)

    monkeypatch.setattr("collector.github_auth.TokenProvider", lambda *a, **k: None)
    monkeypatch.setattr("collector.github_client.GitHubClient", lambda tp, http: SigtermGH())
    _stored(wired.s3, 0)
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert exc.value.code == 143
    assert wired.cw.metrics["RunFailed"] == 1.0
    assert LOCK_KEY not in wired.s3.objects
    assert wired.cw.metrics["ReposFailed"] == 0.0
    assert json.loads(wired.s3.objects[SPEND_STATE_KEY]) == {"pending_tokens": 0}


@pytest.mark.parametrize(
    "body",
    [b"not json", b'{"pending_tokens": true}', b'{"pending_tokens": -5}', b'{"other": 1}'],
    ids=["not-json", "bool-token", "negative", "missing-key"],
)
def test_corrupt_spend_state_fails_closed_before_any_collection(wired, monkeypatch, body):
    wired.s3.objects[SPEND_STATE_KEY] = body
    fake_run = _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    with pytest.raises(ValueError):
        entry.main()
    assert fake_run.calls == []
    assert wired.cw.metrics == {"RunFailed": 1.0}
    assert not any(put["Key"] == SPEND_STATE_KEY for put in wired.s3.puts)
    assert wired.s3.objects[SPEND_STATE_KEY] == body


def test_startup_failure_emit_error_is_logged_and_original_error_propagates(wired, monkeypatch, caplog):
    wired.cw.fail = True
    wired.s3.objects[SPEND_STATE_KEY] = b"not json"
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    with caplog.at_level(logging.ERROR):
        with pytest.raises(ValueError, match="corrupt spend state"):
            entry.main()
    assert any(r.getMessage().startswith("metrics_emit_failed") for r in caplog.records)


def _install_boto3(monkeypatch, clients, calls=None, fail_client=None):
    def client(name, region_name=None, config=None):
        if calls is not None:
            calls.append(f"client:{name}")
        if name == fail_client:
            raise RuntimeError(f"{name} client construction failed")
        return clients[name]

    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = client
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)


def _record_config_reads(monkeypatch, events):
    original = Config.from_env

    def recording():
        events.append("config")
        return original()

    monkeypatch.setattr(Config, "from_env", staticmethod(recording))


@pytest.mark.parametrize(
    ("variable", "value", "error_type"),
    [
        ("KB_ID", "REPLACE_ME", ConfigError),
        ("REPOS", "acme", ConfigError),
        ("SPEND_LIMIT_USD", "lots", ConfigError),
        ("GITHUB_PRIVATE_KEY_PEM", None, KeyError),
    ],
    ids=["placeholder-kb-id", "bad-repos-entry", "non-numeric-spend-limit", "missing-pem-secret"],
)
def test_config_failure_emits_run_failed_and_exits_nonzero(wired, monkeypatch, caplog, variable, value, error_type):
    if value is None:
        monkeypatch.delenv(variable)
    else:
        monkeypatch.setenv(variable, value)
    fake_run = _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    with caplog.at_level(logging.ERROR):
        with pytest.raises(error_type):
            entry.main()
    assert fake_run.calls == []
    assert wired.cw.metrics == {"RunFailed": 1.0}
    startup = [r.getMessage() for r in caplog.records if r.getMessage().startswith("startup_failed")]
    assert len(startup) == 1
    assert variable in startup[0]


def test_cloudwatch_client_is_built_before_the_config_is_read(wired, monkeypatch):
    events: list[str] = []
    _install_boto3(
        monkeypatch,
        {"s3": wired.s3, "cloudwatch": wired.cw, "bedrock-agent": wired.agent},
        calls=events,
    )
    _record_config_reads(monkeypatch, events)
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    entry.main()
    assert events[:2] == ["client:cloudwatch", "config"]


def test_cloudwatch_client_failure_does_not_mask_a_config_error(wired, monkeypatch, caplog):
    _install_boto3(
        monkeypatch,
        {"s3": wired.s3, "cloudwatch": wired.cw, "bedrock-agent": wired.agent},
        fail_client="cloudwatch",
    )
    monkeypatch.setenv("KB_ID", "REPLACE_ME")
    fake_run = _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    with caplog.at_level(logging.ERROR):
        with pytest.raises(ConfigError, match="KB_ID"):
            entry.main()
    assert fake_run.calls == []
    assert any(r.getMessage().startswith("cloudwatch_client_failed") for r in caplog.records)


def test_cloudwatch_client_failure_with_valid_config_fails_the_run_without_collecting(wired, monkeypatch):
    _install_boto3(
        monkeypatch,
        {"s3": wired.s3, "cloudwatch": wired.cw, "bedrock-agent": wired.agent},
        fail_client="cloudwatch",
    )
    fake_run = _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    with pytest.raises(RuntimeError, match="cloudwatch client construction failed"):
        entry.main()
    assert fake_run.calls == []


def test_raising_emit_after_config_failure_is_logged_and_the_config_error_surfaces(wired, monkeypatch, caplog):
    wired.cw.fail = True
    monkeypatch.setenv("KB_ID", "REPLACE_ME")
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    with caplog.at_level(logging.ERROR):
        with pytest.raises(ConfigError, match="KB_ID"):
            entry.main()
    assert any(r.getMessage().startswith("metrics_emit_failed") for r in caplog.records)


def test_unhandled_run_error_propagates_and_main_does_not_emit_a_second_run_failed(wired, monkeypatch):
    _run_patch(monkeypatch, CapturingRun(error=RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        entry.main()
    assert wired.cw.calls == []


BIG_DIFF = "+x = 1\n" * 50_000


def _big_pr_node():
    return {
        "number": 7,
        "title": "t",
        "body": "x" * 10_000,
        "state": "MERGED",
        "mergedAt": "2026-01-01T00:00:00Z",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
        "author": {"login": "a"},
        "labels": {"nodes": []},
        "files": {"nodes": []},
        "commits": {"nodes": []},
        "reviewThreads": {"nodes": []},
        "reviews": {"nodes": []},
        "reviewRequests": {"nodes": []},
        "closingIssuesReferences": {"nodes": []},
        "latestStatus": {"nodes": []},
    }


class OneBigPrGH:
    def iter_pr_pages(self, owner, repo, cursor):
        yield {"nodes": [_big_pr_node()], "pageInfo": {"hasNextPage": False, "endCursor": "C1"}}

    def get_diff(self, owner, repo, number):
        return BIG_DIFF


def test_spend_halt_with_stored_backlog_saves_stored_plus_this_run_and_exits_zero(wired, monkeypatch, process_globals):
    monkeypatch.setenv("SPEND_LIMIT_USD", "0.0001")
    stored = 100
    _stored(wired.s3, stored)
    this_run = estimate_embedding_tokens(
        "acme", "web", build_record(_big_pr_node(), BIG_DIFF, redact, diff_unavailable=False)
    )
    assert this_run > 0

    monkeypatch.setattr("collector.github_auth.TokenProvider", lambda *a, **k: None)
    monkeypatch.setattr("collector.github_client.GitHubClient", lambda tp, http: OneBigPrGH())

    entry.main()

    saved = json.loads(wired.s3.objects[SPEND_STATE_KEY])["pending_tokens"]
    assert saved == stored + this_run
    assert wired.agent.calls == []
    assert wired.cw.metrics["SpendHalt"] == 1.0
    assert wired.cw.metrics["IngestionSkipped"] == 0.0
    assert wired.cw.metrics["RunFailed"] == 0.0


def _seed_repos(s3, *entries):
    repos = [
        {"org": o, "repo": r, "mine": True, "state": st, "added_at": "2026-01-01T00:00:00Z", "added_by": "t"}
        for o, r, st in entries
    ]
    s3.objects[REPOS_CONFIG_KEY] = json.dumps({"repos": repos}).encode()


def _records(s3):
    return [json.loads(p["Body"]) for p in s3.puts if p["Key"].startswith("_runs/")]


def _last_record(s3):
    return _records(s3)[-1]


def _states(s3):
    return {f"{e['org']}/{e['repo']}": e["state"] for e in json.loads(s3.objects[REPOS_CONFIG_KEY])["repos"]}


def test_lake_list_uses_only_active_repos(wired, monkeypatch):
    monkeypatch.delenv("REPOS")
    _seed_repos(wired.s3, ("acme", "web", "active"), ("acme", "new", "pending_backfill"))
    seen = {}

    def fake_run(cfg, *a, **k):
        seen["repos"] = list(cfg.repos)
        return {"run_failed": False}

    _run_patch(monkeypatch, fake_run)
    entry.main()
    assert seen["repos"] == ["acme/web"]
    assert _last_record(wired.s3)["repos"] == ["acme/web"]


def test_lake_list_with_no_active_repos_is_a_startup_failure(wired, monkeypatch):
    monkeypatch.delenv("REPOS")
    _seed_repos(wired.s3, ("acme", "new", "pending_backfill"))
    fake_run = _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    with pytest.raises(ConfigError, match="no active repos"):
        entry.main()
    assert fake_run.calls == []
    assert wired.cw.metrics == {"RunFailed": 1.0}


def test_locked_run_exits_zero_as_skipped_locked_emits_metric_and_leaves_spend_state(wired, monkeypatch, capsys):
    now = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    wired.s3.objects[LOCK_KEY] = json.dumps({"run_id": "other", "acquired_at": now}).encode()
    _stored(wired.s3, 777)
    fake_run = _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    assert entry.main() is None
    assert fake_run.calls == []
    assert wired.cw.metrics == {"CollectorSkippedLocked": 1.0}
    rec = _last_record(wired.s3)
    assert rec["status"] == "skipped_locked"
    assert rec["est_cost_usd"] == 0.0
    assert json.loads(capsys.readouterr().out) == {"skipped": "locked"}
    assert json.loads(wired.s3.objects[SPEND_STATE_KEY]) == {"pending_tokens": 777}
    assert not any(p["Key"] == SPEND_STATE_KEY for p in wired.s3.puts)
    assert json.loads(wired.s3.objects[LOCK_KEY])["run_id"] == "other"


def test_run_record_excludes_seeded_backlog_tokens(wired, monkeypatch):
    _stored(wired.s3, 5000)

    def fake_run(cfg, gh, storage, guard, *a, **k):
        guard.add_tokens(2000)
        return {
            "run_failed": False,
            "halted": False,
            "collected": 4,
            "diff_unavailable": 1,
            "repos_failed": 0,
            "ingestion_job_id": "job-9",
        }

    _run_patch(monkeypatch, fake_run)
    entry.main()
    rec = _last_record(wired.s3)
    assert rec["status"] == "succeeded"
    assert rec["input_tokens"] == 2000
    assert rec["output_tokens"] == 0
    assert rec["est_cost_usd"] == pytest.approx(2000 / 1000 * 0.00011)
    assert rec["cost_basis"] == "embedding_estimate"
    assert rec["counts"] == {"collected": 4, "diff_unavailable": 1, "repos_failed": 0, "ingestion_job_id": "job-9"}
    assert rec["kind"] == "collect"
    assert LOCK_KEY not in wired.s3.objects


def test_portal_backfill_skips_legacy_registry(wired, monkeypatch, mocker):
    monkeypatch.setenv("STORAGE_PROVIDER", "s3")
    monkeypatch.setenv("INGESTION_PROVIDER", "bedrock")
    monkeypatch.setenv("COLLECTOR_PORTAL_JOB", "1")
    monkeypatch.setenv("FULL_BACKFILL", "true")
    monkeypatch.setenv("REPOS", "acme/new")
    activate = mocker.patch.object(entry, "set_repo_state")
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False, "halted": False}))
    entry.main()
    activate.assert_not_called()
    assert _last_record(wired.s3)["kind"] == "backfill"
    assert LOCK_KEY not in wired.s3.objects


def test_successful_backfill_activates_repo(wired, monkeypatch):
    monkeypatch.setenv("COLLECTOR_STRICT_EXIT", "1")
    monkeypatch.setenv("FULL_BACKFILL", "true")
    monkeypatch.setenv("REPOS", "acme/new")
    _seed_repos(wired.s3, ("acme", "new", "pending_backfill"), ("acme", "other", "pending_backfill"))
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False, "halted": False}))
    entry.main()
    assert _states(wired.s3) == {"acme/new": "active", "acme/other": "pending_backfill"}
    assert _last_record(wired.s3)["kind"] == "backfill"


def test_backfill_of_repo_missing_from_list_just_logs(wired, monkeypatch):
    monkeypatch.setenv("FULL_BACKFILL", "true")
    _seed_repos(wired.s3, ("acme", "elsewhere", "pending_backfill"))
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False, "halted": False}))
    entry.main()
    assert _states(wired.s3) == {"acme/elsewhere": "pending_backfill"}


@pytest.mark.parametrize("summary", [{"run_failed": True, "halted": False}, {"run_failed": False, "halted": True}])
def test_failed_or_halted_backfill_keeps_pending(wired, monkeypatch, summary):
    monkeypatch.setenv("FULL_BACKFILL", "true")
    monkeypatch.setenv("REPOS", "acme/new")
    _seed_repos(wired.s3, ("acme", "new", "pending_backfill"))
    _run_patch(monkeypatch, CapturingRun(result=summary))
    try:
        entry.main()
    except SystemExit:
        pass
    assert _states(wired.s3) == {"acme/new": "pending_backfill"}
    assert LOCK_KEY not in wired.s3.objects


def test_run_record_status_spend_halted(wired, monkeypatch):
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False, "halted": True}))
    entry.main()
    assert _last_record(wired.s3)["status"] == "spend_halted"


def test_run_record_status_failed_when_run_failed_and_exits_nonzero(wired, monkeypatch):
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": True, "halted": False}))
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert exc.value.code == 1
    assert _last_record(wired.s3)["status"] == "failed"


def test_run_exception_records_failed_and_reraises(wired, monkeypatch):
    _run_patch(monkeypatch, CapturingRun(error=RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        entry.main()
    rec = _last_record(wired.s3)
    assert rec["status"] == "failed"
    assert "boom" in rec["error"]
    assert LOCK_KEY not in wired.s3.objects


def test_lock_acquire_s3_error_emits_run_failed_and_finishes_record_failed(wired, monkeypatch):
    original = wired.s3.put_object

    def put(**kw):
        if kw["Key"] == LOCK_KEY:
            err = RuntimeError("AccessDenied")
            err.response = {"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}}
            raise err
        return original(**kw)

    monkeypatch.setattr(wired.s3, "put_object", put)
    fake_run = _run_patch(monkeypatch, CapturingRun(result={"run_failed": False}))
    with pytest.raises(RuntimeError, match="AccessDenied"):
        entry.main()
    assert fake_run.calls == []
    assert wired.cw.metrics == {"RunFailed": 1.0}
    assert _last_record(wired.s3)["status"] == "failed"


def test_activation_failure_does_not_fail_job_or_stop_later_repos(wired, monkeypatch, caplog):
    monkeypatch.setenv("FULL_BACKFILL", "true")
    monkeypatch.setenv("REPOS", "acme/one,acme/two")
    _seed_repos(wired.s3, ("acme", "one", "pending_backfill"), ("acme", "two", "pending_backfill"))
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False, "halted": False}))
    real = entry.set_repo_state

    def flaky(s3, bucket, org, repo, state, now_iso):
        if repo == "one":
            raise ConfigError("boom")
        return real(s3, bucket, org, repo, state, now_iso)

    monkeypatch.setattr(entry, "set_repo_state", flaky)
    with caplog.at_level(logging.ERROR):
        entry.main()
    assert _states(wired.s3) == {"acme/one": "pending_backfill", "acme/two": "active"}
    assert _last_record(wired.s3)["status"] == "succeeded"
    assert any(r.getMessage().startswith("repo_activation_failed repo=acme/one") for r in caplog.records)


@pytest.mark.parametrize("variable", ["SPEND_LIMIT_USD", "GITHUB_INSTALLATION_ID", "REPOS", "KB_ID"])
def test_invalid_config_never_reports_raw_values(wired, monkeypatch, caplog, variable):
    value = "REPLACE_sensitive_example"
    monkeypatch.setenv(variable, value)
    with pytest.raises(ConfigError, match=variable) as exc:
        entry.main()
    assert value not in caplog.text
    assert value not in "".join(traceback.format_exception(exc.value))


def test_malformed_lake_entry_does_not_expose_raw_values(wired, monkeypatch, caplog):
    monkeypatch.delenv("REPOS")
    value = "sensitive_example"
    wired.s3.objects[REPOS_CONFIG_KEY] = json.dumps({"repos": [{"added_by": value}]}).encode()
    with pytest.raises(ConfigError) as exc:
        entry.main()
    assert REPOS_CONFIG_KEY in str(exc.value)
    assert REPOS_CONFIG_KEY in caplog.text
    assert value not in caplog.text
    assert value not in "".join(traceback.format_exception(exc.value))
    assert wired.cw.metrics == {"RunFailed": 1.0}


def test_backfill_activation_does_not_log_malformed_entry(wired, monkeypatch, caplog):
    monkeypatch.setenv("FULL_BACKFILL", "true")
    monkeypatch.setenv("REPOS", "example/widgets")
    value = "sensitive_example"
    wired.s3.objects[REPOS_CONFIG_KEY] = json.dumps({"repos": [{"added_by": value}]}).encode()
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False, "halted": False}))
    entry.main()
    assert "repo_activation_failed repo=example/widgets" in caplog.text
    assert value not in caplog.text
    assert _last_record(wired.s3)["status"] == "succeeded"


@pytest.mark.parametrize("variable", ["AWS_REGION", "S3_BUCKET"])
def test_sdk_configuration_failures_hide_raw_values(wired, monkeypatch, caplog, variable):
    from botocore.exceptions import InvalidRegionError, ParamValidationError

    value = "sensitive example"
    monkeypatch.setenv(variable, value)

    def invalid_region(name, region_name, config):
        raise InvalidRegionError(region_name=region_name)

    def invalid_bucket(Bucket, Key):
        raise ParamValidationError(report=f"Invalid bucket name {Bucket}")

    if variable == "AWS_REGION":
        monkeypatch.setattr(sys.modules["boto3"], "client", invalid_region)
    else:
        monkeypatch.setattr(wired.s3, "get_object", invalid_bucket)

    with pytest.raises(Exception) as exc:
        entry.main()
    assert value not in caplog.text
    assert value not in "".join(traceback.format_exception(exc.value))
    assert isinstance(exc.value, ConfigError)
    assert variable in str(exc.value)
    assert wired.cw.metrics == ({} if variable == "AWS_REGION" else {"RunFailed": 1.0})


def test_sdk_failure_reporting_does_not_log_service_messages(wired, monkeypatch, caplog):
    from botocore.exceptions import ClientError

    def failed_metric(**kwargs):
        raise ClientError({"Error": {"Code": "InvalidParameter", "Message": "sensitive example"}}, "PutMetricData")

    monkeypatch.setattr(wired.cw, "put_metric_data", failed_metric)
    monkeypatch.setenv("KB_ID", "REPLACE_ME")
    with pytest.raises(ConfigError, match="KB_ID") as exc:
        entry.main()
    assert "sensitive example" not in caplog.text
    assert "sensitive example" not in "".join(traceback.format_exception(exc.value))


def test_lock_service_error_is_sanitized_in_run_record_and_traceback(wired, monkeypatch, caplog):
    from botocore.exceptions import ClientError

    def failed_lock(*args):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "sensitive example"}}, "PutObject")

    monkeypatch.setattr(entry, "acquire_collector_lock", failed_lock)
    with pytest.raises(RuntimeError, match="ClientError") as exc:
        entry.main()
    assert "sensitive example" not in caplog.text
    assert "sensitive example" not in "".join(traceback.format_exception(exc.value))
    assert "sensitive example" not in _last_record(wired.s3)["error"]
    assert wired.cw.metrics == {"RunFailed": 1.0}


@pytest.mark.parametrize("locked,exit_code", [(True, 20), (False, 21)])
def test_strict_managed_exit_codes(wired, monkeypatch, locked, exit_code):
    monkeypatch.setenv("COLLECTOR_STRICT_EXIT", "1")
    if locked:
        now = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
        wired.s3.objects[LOCK_KEY] = json.dumps({"run_id": "other", "acquired_at": now}).encode()
    _run_patch(monkeypatch, CapturingRun(result={"run_failed": False, "halted": True}))
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert exc.value.code == exit_code
