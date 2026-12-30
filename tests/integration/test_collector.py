import json
import logging
from unittest.mock import MagicMock

import pytest

from collector.collector import parse_year, run, should_keep
from collector.github_client import DiffUnavailable, GitHubGraphQLError
from collector.redact import redact
from collector.spend_guard import SpendGuard, SpendGuardNotSeeded
from core.contracts import PartialDiff


def _node(number, updated="2026-01-01T00:00:00Z", body="b"):
    return {
        "number": number,
        "title": "t",
        "body": body,
        "state": "MERGED",
        "mergedAt": "2026-01-01T00:00:00Z",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": updated,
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


BIG_BODY = "x" * 10_000


def _bad_node(number, updated="2026-01-01T00:00:00Z"):

    return {k: v for k, v in _node(number, updated=updated).items() if k != "reviews"}


class Conflict(Exception):
    pass


class Validation(Exception):
    pass


class FakeSpendState:
    def __init__(self, stored=0, fail=False, read_error=None):
        self.store = MagicMock()
        self.store.read.return_value = None
        self.stored = stored
        self.fail = fail
        self.read_error = read_error
        self.written: list[int] = []

    def read_pending_tokens(self):
        if self.read_error is not None:
            raise self.read_error
        return self.stored

    def write_pending_tokens(self, tokens):
        if self.fail:
            raise OSError("s3 unavailable")
        self.stored = tokens
        self.written.append(tokens)


class FakeCW:
    def __init__(self, fail=False):
        self.metrics: dict[str, tuple[float, str]] = {}
        self.fail = fail

    def put_metric_data(self, Namespace, MetricData):
        if self.fail:
            raise RuntimeError("cloudwatch down")
        assert Namespace == "PRCollector"
        for m in MetricData:
            self.metrics[m["MetricName"]] = (m["Value"], m["Unit"])


class FakeAgent:
    class exceptions:
        ConflictException = Conflict

    def __init__(self, error=None):
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def start_ingestion_job(self, knowledgeBaseId, dataSourceId, clientToken):
        self.calls.append((knowledgeBaseId, dataSourceId))
        if self.error is not None:
            raise self.error
        return {"ingestionJob": {"ingestionJobId": "job-9"}}


class FakeGH:
    def __init__(self, pages_by_repo, diff_errors=(), diff_text="diff", patch_texts=None):
        self.pages_by_repo = pages_by_repo
        self.diff_errors = set(diff_errors)

        self.patch_texts = patch_texts or {}
        self.patch_calls: list[int] = []
        self.diff_text = diff_text
        self.cursors_seen: list[tuple[str, str, str | None]] = []
        self.pages_consumed = 0

    def iter_pr_pages(self, owner, repo, cursor):
        self.cursors_seen.append((owner, repo, cursor))
        return self._pages(self.pages_by_repo[f"{owner}/{repo}"])

    def _pages(self, value):
        if isinstance(value, Exception):
            raise value
        for page in value:
            if isinstance(page, Exception):
                raise page
            self.pages_consumed += 1
            yield page

    def get_diff(self, owner, repo, number):
        if number in self.diff_errors:
            raise DiffUnavailable("406")
        return self.diff_text

    def get_pull_files_patch(self, owner, repo, number):
        self.patch_calls.append(number)
        if number not in self.patch_texts:
            raise DiffUnavailable("no patches")
        return self.patch_texts[number]


def _cfg(repos, full_backfill=False, since_months=12):
    cfg = MagicMock()
    cfg.repos = repos
    cfg.since_months = since_months
    cfg.full_backfill = full_backfill
    cfg.kb_id = "kb-123"
    cfg.kb_data_source_id = "ds-123"
    return cfg


def _storage(ckpt=None):
    storage = MagicMock()
    storage.read_checkpoint.return_value = ckpt or {"resume_cursor": None, "watermark": None}
    return storage


def _page(nodes, has_next=False, end="C1"):
    return {"pageInfo": {"hasNextPage": has_next, "endCursor": end}, "nodes": nodes}


def _written(storage):
    return {c.args[3]: c.args[4] for c in storage.write_record.call_args_list}


def _checkpoint_fails_for(repo_name):
    def write(org, repo, resume_cursor, watermark):
        if repo == repo_name:
            raise OSError("s3 unavailable")

    return write


def _record_failed_for(number):
    def write(org, repo, year, pr_number, record):
        if pr_number == number:
            raise OSError("s3 put failed")

    return write


def _widgets_checkpoints(storage):

    return [c.args[2:] for c in storage.write_checkpoint.call_args_list if c.args[:2] == ("example", "widgets")]


def _pr_error_lines(caplog, pr):
    return [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and f"pr_failed repo=example/widgets pr={pr} " in r.getMessage()
    ]


def test_parse_year_prefers_merged():
    assert parse_year("2026-01-02T00:00:00Z", "2025-01-01T00:00:00Z") == 2026
    assert parse_year(None, "2025-01-01T00:00:00Z") == 2025
    assert parse_year(None, None) == 0


def test_should_keep_window_and_backfill():
    merged = {"state": "MERGED", "mergedAt": "2026-01-01T00:00:00Z"}
    old = {"state": "MERGED", "mergedAt": "2020-01-01T00:00:00Z"}
    open_pr = {"state": "OPEN", "mergedAt": None}
    assert should_keep(merged, "2025-06-20T00:00:00Z", False) is True
    assert should_keep(old, "2025-06-20T00:00:00Z", False) is False
    assert should_keep(old, "2025-06-20T00:00:00Z", True) is True
    assert should_keep(open_pr, "2025-06-20T00:00:00Z", False) is False


def test_run_collects_and_triggers_ingestion():
    cfg = MagicMock()
    cfg.repos = ["example/widgets"]
    cfg.since_months = 12
    cfg.full_backfill = False
    cfg.kb_id = "kb-123"
    cfg.kb_data_source_id = "ds-123"

    gh = MagicMock()
    gh.iter_pr_pages.return_value = iter(
        [
            {
                "pageInfo": {"hasNextPage": False, "endCursor": "C1"},
                "nodes": [_node(7)],
            }
        ]
    )
    gh.get_diff.return_value = "diff"
    storage = MagicMock()
    storage.read_checkpoint.return_value = {"resume_cursor": None, "watermark": None}
    guard = SpendGuard(limit_usd=1000.0)
    cw = MagicMock()
    agent = MagicMock()
    agent.start_ingestion_job.return_value = {"ingestionJob": {"ingestionJobId": "job-9"}}

    summary = run(
        cfg, gh, storage, guard, cw, agent, redact, now_iso="2026-06-20T00:00:00Z", spend_state=FakeSpendState()
    )
    assert summary["collected"] == 1
    assert summary["halted"] is False
    assert summary["ingestion_job_id"] == "job-9"
    storage.write_record.assert_called_once()

    storage.write_checkpoint.assert_called_with("example", "widgets", None, "2026-01-01T00:00:00Z")


def test_run_incremental_stops_at_watermark():
    cfg = MagicMock()
    cfg.repos = ["example/widgets"]
    cfg.since_months = 12
    cfg.full_backfill = False
    cfg.kb_id = "kb-123"
    cfg.kb_data_source_id = "ds-123"

    gh = MagicMock()

    new = _node(9, updated="2026-06-19T00:00:00Z")
    old = _node(5, updated="2026-05-01T00:00:00Z")
    gh.iter_pr_pages.return_value = iter(
        [
            {
                "pageInfo": {"hasNextPage": True, "endCursor": "C1"},
                "nodes": [new, old],
            }
        ]
    )
    gh.get_diff.return_value = "diff"
    storage = MagicMock()
    storage.read_checkpoint.return_value = {"resume_cursor": None, "watermark": "2026-06-01T00:00:00Z"}
    guard = SpendGuard(limit_usd=1000.0)
    cw = MagicMock()
    agent = MagicMock()
    agent.start_ingestion_job.return_value = {"ingestionJob": {"ingestionJobId": "job-9"}}

    summary = run(
        cfg, gh, storage, guard, cw, agent, redact, now_iso="2026-06-20T00:00:00Z", spend_state=FakeSpendState()
    )

    assert summary["collected"] == 1
    storage.write_record.assert_called_once()

    storage.write_checkpoint.assert_called_with("example", "widgets", None, "2026-06-19T00:00:00Z")


def test_run_halts_on_spend_limit():
    cfg = MagicMock()
    cfg.repos = ["example/widgets"]
    cfg.since_months = 12
    cfg.full_backfill = True
    cfg.kb_id = "kb-123"
    cfg.kb_data_source_id = "ds-123"

    big_body = "x" * 10_000
    gh = MagicMock()
    gh.iter_pr_pages.return_value = iter(
        [
            {
                "pageInfo": {"hasNextPage": False, "endCursor": "C1"},
                "nodes": [_node(n, body=big_body) for n in range(50)],
            }
        ]
    )
    gh.get_diff.return_value = "diff"
    storage = MagicMock()
    storage.read_checkpoint.return_value = {"resume_cursor": None, "watermark": None}
    guard = SpendGuard(limit_usd=0.01)
    cw = MagicMock()
    agent = MagicMock()
    agent.start_ingestion_job.return_value = {"ingestionJob": {"ingestionJobId": "job-x"}}

    summary = run(
        cfg, gh, storage, guard, cw, agent, redact, now_iso="2026-06-20T00:00:00Z", spend_state=FakeSpendState()
    )
    assert summary["halted"] is True
    assert summary["ingestion_job_id"] is None
    agent.start_ingestion_job.assert_not_called()
    cw.put_metric_data.assert_called()


def test_run_diff_unavailable_pr_is_still_written():
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7), _node(8)])]}, diff_errors={8})
    storage = _storage()
    cw = FakeCW()

    summary = run(
        cfg,
        gh,
        storage,
        SpendGuard(limit_usd=1000.0),
        cw,
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=FakeSpendState(),
    )

    assert summary["collected"] == 2
    assert summary["diff_unavailable"] == 1
    record = _written(storage)[8]
    assert record["diff_unavailable"] is True
    assert record["diff"] == ""
    assert cw.metrics["PRsDiffUnavailable"] == (1.0, "Count")
    assert cw.metrics["RunFailed"] == (0.0, "Count")


def _run_simple(gh, storage, cw):
    return run(
        _cfg(["example/widgets"]),
        gh,
        storage,
        SpendGuard(limit_usd=1000.0),
        cw,
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=FakeSpendState(),
    )


def test_run_diff_406_falls_back_to_file_patches(caplog):
    gh = FakeGH(
        {"example/widgets": [_page([_node(7), _node(8)])]},
        diff_errors={8},
        patch_texts={8: "diff --git a/x b/x\n+fallback"},
    )
    storage = _storage()
    cw = FakeCW()
    with caplog.at_level("INFO"):
        summary = _run_simple(gh, storage, cw)
    record = _written(storage)[8]
    assert record["diff_unavailable"] is False
    assert "+fallback" in record["diff"]
    assert gh.patch_calls == [8]
    assert summary["diff_unavailable"] == 0
    assert summary["diff_from_files_fallback"] == 1
    assert cw.metrics["PRsDiffUnavailable"] == (0.0, "Count")
    assert cw.metrics["PRsDiffFromFilesFallback"] == (1.0, "Count")
    assert "diff_from_files_fallback" in caplog.text


def test_run_fallback_failure_keeps_diff_unavailable():
    gh = FakeGH(
        {"example/widgets": [_page([_node(7), _node(8)])]},
        diff_errors={7, 8},
        patch_texts={7: "diff --git a/x b/x\n+p"},
    )
    storage = _storage()
    cw = FakeCW()
    summary = _run_simple(gh, storage, cw)
    assert _written(storage)[8]["diff_unavailable"] is True
    assert _written(storage)[8]["diff"] == ""
    assert _written(storage)[7]["diff_unavailable"] is False
    assert summary["diff_unavailable"] == 1
    assert summary["diff_from_files_fallback"] == 1
    assert cw.metrics["PRsDiffUnavailable"] == (1.0, "Count")


def test_run_marks_a_record_built_from_a_partial_file_patch():
    gh = FakeGH(
        {"example/widgets": [_page([_node(8)])]},
        diff_errors={8},
        patch_texts={8: PartialDiff("diff --git a/x b/x\n+partial")},
    )
    storage = _storage()
    _run_simple(gh, storage, FakeCW())
    assert _written(storage)[8]["truncated"] == ["diff"]


def test_run_failing_repo_does_not_block_next_repo(caplog):
    cfg = _cfg(["example/widgets", "example/api"])
    gh = FakeGH({"example/widgets": GitHubGraphQLError("GraphQL errors: boom"), "example/api": [_page([_node(7)])]})
    storage = _storage()
    cw = FakeCW()
    agent = FakeAgent()

    summary = run(
        cfg,
        gh,
        storage,
        SpendGuard(limit_usd=1000.0),
        cw,
        agent,
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=FakeSpendState(),
    )

    assert summary["repos_failed"] == 1
    assert summary["collected"] == 1
    assert summary["run_failed"] is True
    assert all(c.args[:2] != ("example", "widgets") for c in storage.write_checkpoint.call_args_list)
    assert summary["ingestion_job_id"] == "job-9"
    assert cw.metrics["ReposFailed"] == (1.0, "Count")
    assert cw.metrics["RunFailed"] == (1.0, "Count")
    assert "repo_failed repo=example/widgets" in caplog.text


def test_run_resumes_from_stored_cursor():
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(3)])]})
    storage = _storage({"resume_cursor": "C0", "watermark": None})

    run(
        cfg,
        gh,
        storage,
        SpendGuard(limit_usd=1000.0),
        FakeCW(),
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=FakeSpendState(),
    )

    assert gh.cursors_seen == [("example", "widgets", "C0")]


def test_run_first_incremental_run_stops_at_since_window():
    cfg = _cfg(["example/widgets"], full_backfill=False, since_months=12)
    gh = FakeGH(
        {
            "example/widgets": [
                _page(
                    [_node(9, updated="2026-01-01T00:00:00Z"), _node(5, updated="2020-01-01T00:00:00Z")], has_next=True
                ),
                _page([_node(4)]),
            ]
        }
    )
    storage = _storage()

    summary = run(
        cfg,
        gh,
        storage,
        SpendGuard(limit_usd=1000.0),
        FakeCW(),
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=FakeSpendState(),
    )

    assert summary["collected"] == 1
    assert gh.pages_consumed == 1
    storage.write_checkpoint.assert_called_with("example", "widgets", None, "2026-01-01T00:00:00Z")


def test_run_halt_in_first_repo_stops_all_repos():
    cfg = _cfg(["example/widgets", "example/api"])
    gh = FakeGH(
        {
            "example/widgets": [_page([_node(1, body=BIG_BODY), _node(2, body=BIG_BODY)])],
            "example/api": [_page([_node(7)])],
        }
    )
    storage = _storage()
    guard = SpendGuard(limit_usd=0.0001)
    spend_state = FakeSpendState()
    cw = FakeCW()
    agent = FakeAgent()

    summary = run(
        cfg,
        gh,
        storage,
        guard,
        cw,
        agent,
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=spend_state,
    )

    assert summary["halted"] is True
    assert gh.cursors_seen == [("example", "widgets", None)]
    assert summary["repos_failed"] == 0
    assert summary["run_failed"] is False
    assert cw.metrics["SpendHalt"] == (1.0, "Count")
    assert cw.metrics["IngestionSkipped"] == (0.0, "Count")
    assert spend_state.written == [guard.tokens]
    assert guard.tokens > 0
    assert set(_written(storage)) == {1}
    storage.write_checkpoint.assert_not_called()
    assert agent.calls == []


def test_run_seeded_backlog_over_limit_halts_before_collecting():
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})
    guard = SpendGuard(limit_usd=0.10, initial_tokens=1_000_000)
    spend_state = FakeSpendState(stored=1_000_000)
    cw = FakeCW()

    summary = run(
        cfg,
        gh,
        _storage(),
        guard,
        cw,
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=spend_state,
    )

    assert summary["halted"] is True
    assert gh.cursors_seen == []
    assert spend_state.stored == 1_000_000
    assert spend_state.written == []
    assert cw.metrics["RunFailed"] == (0.0, "Count")


def test_run_success_resets_backlog_and_emits_all_metrics():
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})
    spend_state = FakeSpendState()
    cw = FakeCW()

    run(
        cfg,
        gh,
        _storage(),
        SpendGuard(limit_usd=1000.0),
        cw,
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=spend_state,
    )

    assert len(spend_state.written) == 2 and spend_state.written[0] > 0 and spend_state.written[1] == 0
    assert set(cw.metrics) == {
        "PRsCollected",
        "PRsDiffUnavailable",
        "PRsDiffFromFilesFallback",
        "ReposFailed",
        "RunFailed",
        "SpendHalt",
        "IngestionSkipped",
        "EmbeddingSpendUSD",
    }
    assert cw.metrics["EmbeddingSpendUSD"][1] == "None"


def test_run_ingestion_conflict_keeps_backlog():
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})
    guard = SpendGuard(limit_usd=1000.0)
    spend_state = FakeSpendState()
    cw = FakeCW()

    summary = run(
        cfg,
        gh,
        _storage(),
        guard,
        cw,
        FakeAgent(Conflict()),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=spend_state,
    )

    assert summary["ingestion_skipped"] is True
    assert summary["run_failed"] is False
    assert cw.metrics["IngestionSkipped"] == (1.0, "Count")
    assert spend_state.written == [guard.tokens]
    assert guard.tokens > 0


def test_run_unhandled_error_still_emits_metrics_and_keeps_backlog():
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})
    guard = SpendGuard(limit_usd=1000.0)
    spend_state = FakeSpendState()
    cw = FakeCW()

    with pytest.raises(Validation):
        run(
            cfg,
            gh,
            _storage(),
            guard,
            cw,
            FakeAgent(Validation()),
            redact,
            now_iso="2026-06-20T00:00:00Z",
            spend_state=spend_state,
        )

    assert cw.metrics["RunFailed"] == (1.0, "Count")
    assert cw.metrics["PRsCollected"] == (1.0, "Count")
    assert spend_state.written == [guard.tokens]


def test_run_unhandled_error_is_not_counted_as_ingestion_skipped():
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})
    cw = FakeCW()

    with pytest.raises(Validation):
        run(
            cfg,
            gh,
            _storage(),
            SpendGuard(limit_usd=1000.0),
            cw,
            FakeAgent(Validation()),
            redact,
            now_iso="2026-06-20T00:00:00Z",
            spend_state=FakeSpendState(),
        )

    assert cw.metrics["IngestionSkipped"] == (0.0, "Count")


def test_run_metric_failure_does_not_mask_result(caplog):
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})

    summary = run(
        cfg,
        gh,
        _storage(),
        SpendGuard(limit_usd=1000.0),
        FakeCW(fail=True),
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=FakeSpendState(),
    )

    assert summary["run_failed"] is False
    assert "metrics_emit_failed" in caplog.text


def test_run_spend_state_write_failure_counts_as_run_failure(caplog):
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})
    cw = FakeCW()

    summary = run(
        cfg,
        gh,
        _storage(),
        SpendGuard(limit_usd=1000.0),
        cw,
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=FakeSpendState(fail=True),
    )

    assert summary["run_failed"] is True
    assert cw.metrics["RunFailed"] == (1.0, "Count")
    assert "spend_state_write_failed" in caplog.text


def test_run_logs_repo_start_and_done(caplog):
    caplog.set_level(logging.INFO, logger="collector.collector")
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})

    run(
        cfg,
        gh,
        _storage(),
        SpendGuard(limit_usd=1000.0),
        FakeCW(),
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=FakeSpendState(),
    )

    assert "repo_start repo=example/widgets" in caplog.text
    assert "repo_done repo=example/widgets collected=1 pages=1" in caplog.text


def test_run_unseeded_guard_with_stored_backlog_fails_before_collecting():
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})
    spend_state = FakeSpendState(stored=1_000_000)
    cw = FakeCW()

    with pytest.raises(SpendGuardNotSeeded):
        run(
            cfg,
            gh,
            _storage(),
            SpendGuard(limit_usd=1000.0),
            cw,
            FakeAgent(),
            redact,
            now_iso="2026-06-20T00:00:00Z",
            spend_state=spend_state,
        )

    assert gh.cursors_seen == []
    assert spend_state.written == []
    assert cw.metrics["RunFailed"] == (1.0, "Count")


def test_run_seeded_halt_saves_stored_plus_this_run():
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(1, body=BIG_BODY)])]})
    guard = SpendGuard(limit_usd=0.00012, initial_tokens=1000)
    spend_state = FakeSpendState(stored=1000)

    summary = run(
        cfg,
        gh,
        _storage(),
        guard,
        FakeCW(),
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=spend_state,
    )

    assert summary["halted"] is True
    assert spend_state.written == [guard.tokens]
    assert guard.tokens > 1000


def test_run_seeded_conflict_keeps_stored_plus_this_run():
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})
    guard = SpendGuard(limit_usd=1000.0, initial_tokens=500_000)
    spend_state = FakeSpendState(stored=500_000)

    summary = run(
        cfg,
        gh,
        _storage(),
        guard,
        FakeCW(),
        FakeAgent(Conflict()),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=spend_state,
    )

    assert summary["ingestion_skipped"] is True
    assert spend_state.written == [guard.tokens]
    assert guard.tokens > 500_000


def test_run_seeded_success_resets_backlog_only_after_a_started_job():
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})
    guard = SpendGuard(limit_usd=1000.0, initial_tokens=500_000)
    spend_state = FakeSpendState(stored=500_000)

    summary = run(
        cfg,
        gh,
        _storage(),
        guard,
        FakeCW(),
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=spend_state,
    )

    assert summary["ingestion_job_id"] == "job-9"
    assert spend_state.written == [guard.tokens, 0]


def test_run_seeded_validation_error_keeps_stored_plus_this_run():
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})
    guard = SpendGuard(limit_usd=1000.0, initial_tokens=500_000)
    spend_state = FakeSpendState(stored=500_000)

    with pytest.raises(Validation):
        run(
            cfg,
            gh,
            _storage(),
            guard,
            FakeCW(),
            FakeAgent(Validation()),
            redact,
            now_iso="2026-06-20T00:00:00Z",
            spend_state=spend_state,
        )

    assert spend_state.written == [guard.tokens]
    assert guard.tokens > 500_000


@pytest.mark.parametrize("error", [OSError("s3 down"), ValueError("corrupt spend state")])
def test_run_unreadable_spend_state_fails_without_writing(error):
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})
    spend_state = FakeSpendState(read_error=error)
    cw = FakeCW()

    with pytest.raises(type(error)):
        run(
            cfg,
            gh,
            _storage(),
            SpendGuard(limit_usd=1000.0),
            cw,
            FakeAgent(),
            redact,
            now_iso="2026-06-20T00:00:00Z",
            spend_state=spend_state,
        )

    assert gh.cursors_seen == []
    assert spend_state.written == []
    assert cw.metrics["RunFailed"] == (1.0, "Count")


def test_run_malformed_pr_is_skipped_and_repo_keeps_collecting(caplog):
    cfg = _cfg(["example/widgets", "example/api"])
    gh = FakeGH(
        {
            "example/widgets": [_page([_node(7), _bad_node(6), _node(5)], has_next=True), _page([_node(4)])],
            "example/api": [_page([_node(3)])],
        }
    )
    storage = _storage()
    cw = FakeCW()

    summary = run(
        cfg,
        gh,
        storage,
        SpendGuard(limit_usd=1000.0),
        cw,
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=FakeSpendState(),
    )

    assert set(_written(storage)) == {7, 5, 4, 3}
    assert summary["repos_failed"] == 1
    assert cw.metrics["ReposFailed"] == (1.0, "Count")
    assert len(_pr_error_lines(caplog, 6)) == 1

    assert _widgets_checkpoints(storage) == [(None, "2026-01-01T00:00:00Z")]
    storage.write_checkpoint.assert_any_call("example", "api", None, "2026-01-01T00:00:00Z")
    assert summary["ingestion_job_id"] == "job-9"


def test_run_second_malformed_pr_counts_repo_failure_once(caplog):
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_bad_node(6), _bad_node(5), _node(4)])]})
    cw = FakeCW()

    summary = run(
        cfg,
        gh,
        _storage(),
        SpendGuard(limit_usd=1000.0),
        cw,
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=FakeSpendState(),
    )

    assert summary["repos_failed"] == 1
    assert cw.metrics["ReposFailed"] == (1.0, "Count")
    assert len(_pr_error_lines(caplog, 6)) == 1
    assert len(_pr_error_lines(caplog, 5)) == 1


def test_run_write_record_failure_skips_only_that_pr(caplog):
    cfg = _cfg(["example/widgets"])
    gh = FakeGH({"example/widgets": [_page([_node(8), _node(7), _node(6)])]})
    storage = _storage()
    storage.write_record.side_effect = _record_failed_for(7)
    cw = FakeCW()

    summary = run(
        cfg,
        gh,
        storage,
        SpendGuard(limit_usd=1000.0),
        cw,
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=FakeSpendState(),
    )

    assert summary["collected"] == 2
    assert summary["repos_failed"] == 1
    assert len(_pr_error_lines(caplog, 7)) == 1
    assert _widgets_checkpoints(storage) == [(None, "2026-01-01T00:00:00Z")]


def test_run_checkpoint_write_failure_fails_repo_and_run_continues(caplog):
    cfg = _cfg(["example/widgets", "example/api"])
    gh = FakeGH({"example/widgets": [_page([_node(7)])], "example/api": [_page([_node(3)])]})
    storage = _storage()
    storage.write_checkpoint.side_effect = _checkpoint_fails_for("widgets")
    cw = FakeCW()

    summary = run(
        cfg,
        gh,
        storage,
        SpendGuard(limit_usd=1000.0),
        cw,
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=FakeSpendState(),
    )

    assert summary["repos_failed"] == 1
    assert summary["collected"] == 2
    assert summary["ingestion_job_id"] == "job-9"
    assert summary["run_failed"] is True
    assert "repo_failed repo=example/widgets" in caplog.text
    storage.write_checkpoint.assert_any_call("example", "api", None, "2026-01-01T00:00:00Z")


def _ts(day):
    return f"2026-06-{day:02d}T00:00:00Z"


class PagedGH:
    """GitHub-like walk over one night's PRs: newest first, `page_size` per page, endCursor = last updatedAt."""

    def __init__(self, nodes, page_size=2):
        self.nodes = sorted(nodes, key=lambda n: n["updatedAt"], reverse=True)
        self.page_size = page_size

        self.requested: list[int] = []

    def iter_pr_pages(self, owner, repo, cursor):
        rest = [n for n in self.nodes if cursor is None or n["updatedAt"] < cursor]
        return self._pages(rest)

    def _pages(self, rest):
        for start in range(0, len(rest), self.page_size):
            chunk = rest[start : start + self.page_size]
            has_next = start + self.page_size < len(rest)
            yield {"pageInfo": {"hasNextPage": has_next, "endCursor": chunk[-1]["updatedAt"]}, "nodes": chunk}

    def get_diff(self, owner, repo, number):
        self.requested.append(number)
        return "diff"


class FakeStorage:
    """Dict-backed checkpoints and records, so one repo's state carries from night to night."""

    def __init__(self):
        self.checkpoints: dict[tuple[str, str], dict] = {}
        self.checkpoint_writes: list[tuple] = []
        self.records: dict[int, dict] = {}

    def read_checkpoint(self, org, repo):
        return dict(self.checkpoints.get((org, repo), {"resume_cursor": None, "watermark": None}))

    def write_checkpoint(self, org, repo, resume_cursor, watermark):
        self.checkpoint_writes.append((org, repo, resume_cursor, watermark))
        self.checkpoints[(org, repo)] = {"resume_cursor": resume_cursor, "watermark": watermark}

    def write_record(self, org, repo, year, number, record):
        self.records[number] = record


def _run_repo(gh, storage, full_backfill=False):
    return run(
        _cfg(["example/widgets"], full_backfill=full_backfill),
        gh,
        storage,
        SpendGuard(limit_usd=1000.0),
        FakeCW(),
        FakeAgent(),
        redact,
        now_iso="2026-06-20T00:00:00Z",
        spend_state=FakeSpendState(),
    )


def test_bad_pr_on_page_two_does_not_hide_new_prs_on_later_nights(caplog):
    storage = FakeStorage()
    night1 = [_node(9, _ts(9)), _node(8, _ts(8)), _bad_node(7, _ts(7)), _node(6, _ts(6)), _node(5, _ts(5))]

    _run_repo(PagedGH(night1), storage)

    assert set(storage.records) == {9, 8, 6, 5}
    assert storage.checkpoints[("example", "widgets")] == {"resume_cursor": None, "watermark": _ts(7)}

    caplog.clear()
    night2 = night1 + [_node(10, _ts(10)), _node(11, _ts(11))]
    summary = _run_repo(PagedGH(night2), storage)

    assert {10, 11} <= set(storage.records)
    assert summary["repos_failed"] == 1
    assert len(_pr_error_lines(caplog, 7)) == 1
    assert storage.checkpoints[("example", "widgets")] == {"resume_cursor": None, "watermark": _ts(7)}

    caplog.clear()
    night3 = night2 + [_node(12, _ts(12))]
    summary = _run_repo(PagedGH(night3), storage)

    assert 12 in storage.records
    assert summary["repos_failed"] == 1
    assert len(_pr_error_lines(caplog, 7)) == 1


def test_bad_pr_on_page_one_is_retried_after_newer_prs_push_it_down(caplog):
    storage = FakeStorage()

    _run_repo(PagedGH([_bad_node(9, _ts(9)), _node(8, _ts(8)), _node(7, _ts(7))]), storage)

    assert set(storage.records) == {8, 7}
    assert storage.checkpoints[("example", "widgets")] == {"resume_cursor": None, "watermark": _ts(9)}

    caplog.clear()
    summary = _run_repo(
        PagedGH([_node(10, _ts(10)), _bad_node(9, _ts(9)), _node(8, _ts(8)), _node(7, _ts(7))]), storage
    )

    assert 10 in storage.records
    assert summary["repos_failed"] == 1
    assert len(_pr_error_lines(caplog, 9)) == 1
    assert storage.checkpoints[("example", "widgets")] == {"resume_cursor": None, "watermark": _ts(9)}

    caplog.clear()
    night3 = [_node(11, _ts(11)), _node(10, _ts(10)), _bad_node(9, _ts(9)), _node(8, _ts(8)), _node(7, _ts(7))]
    summary = _run_repo(PagedGH(night3), storage)

    assert 11 in storage.records
    assert len(_pr_error_lines(caplog, 9)) == 1


def test_two_bad_prs_set_the_watermark_to_the_older_one():
    storage = FakeStorage()
    nodes = [_bad_node(9, _ts(9)), _node(8, _ts(8)), _bad_node(7, _ts(7)), _node(6, _ts(6))]

    summary = _run_repo(PagedGH(nodes), storage)

    assert summary["repos_failed"] == 1
    assert storage.checkpoints[("example", "widgets")] == {"resume_cursor": None, "watermark": _ts(7)}


def test_two_bad_prs_with_an_older_stored_watermark_set_it_to_the_older_bad_pr():
    storage = FakeStorage()
    storage.checkpoints[("example", "widgets")] = {"resume_cursor": None, "watermark": _ts(5)}
    nodes = [_bad_node(9, _ts(9)), _node(8, _ts(8)), _bad_node(7, _ts(7)), _node(6, _ts(6))]

    summary = _run_repo(PagedGH(nodes), storage)

    assert summary["repos_failed"] == 1
    assert storage.checkpoints[("example", "widgets")] == {"resume_cursor": None, "watermark": _ts(7)}


def test_incremental_walk_with_a_bad_pr_advances_the_watermark_to_it(caplog):

    storage = FakeStorage()
    storage.checkpoints[("example", "widgets")] = {"resume_cursor": None, "watermark": _ts(5)}
    night1 = [_node(9, _ts(9)), _node(8, _ts(8)), _bad_node(7, _ts(7)), _node(6, _ts(6))]
    gh1 = PagedGH(night1)

    _run_repo(gh1, storage)

    assert storage.checkpoints[("example", "widgets")] == {"resume_cursor": None, "watermark": _ts(7)}
    assert sorted(gh1.requested) == [6, 7, 8, 9]

    caplog.clear()
    gh2 = PagedGH(night1 + [_node(11, _ts(11))])
    summary = _run_repo(gh2, storage)

    assert sorted(gh2.requested) == [7, 8, 9, 11]
    assert summary["repos_failed"] == 1
    assert len(_pr_error_lines(caplog, 7)) == 1
    assert storage.checkpoints[("example", "widgets")] == {"resume_cursor": None, "watermark": _ts(7)}


@pytest.mark.parametrize("old_watermark,expected", [(None, None), (_ts(5), _ts(5))])
def test_bad_pr_without_updated_at_keeps_the_old_watermark(old_watermark, expected):
    no_updated_at = _bad_node(7)
    del no_updated_at["updatedAt"]
    gh = FakeGH({"example/widgets": [_page([_node(8, _ts(8)), no_updated_at])]})
    storage = _storage({"resume_cursor": None, "watermark": old_watermark})

    summary = _run_repo(gh, storage)

    assert summary["repos_failed"] == 1
    assert _widgets_checkpoints(storage) == [(None, expected)]


def test_bad_pr_then_page_fetch_failure_keeps_cursor_and_writes_no_final_checkpoint(caplog):
    gh = FakeGH(
        {
            "example/widgets": [
                _page([_node(10, _ts(10)), _node(9, _ts(9))], has_next=True, end=_ts(9)),
                _page([_bad_node(8, _ts(8)), _node(7, _ts(7))], has_next=True, end=_ts(7)),
                GitHubGraphQLError("GraphQL errors: boom"),
            ]
        }
    )
    storage = _storage()

    summary = _run_repo(gh, storage)

    assert summary["repos_failed"] == 1

    assert _widgets_checkpoints(storage) == [(_ts(9), None)]
    assert len(_pr_error_lines(caplog, 8)) == 1


@pytest.mark.parametrize("old_watermark,expected", [(_ts(9), _ts(7)), (_ts(5), _ts(7))])
def test_skipped_pr_watermark_is_the_oldest_skipped_updated_at(old_watermark, expected):

    gh = FakeGH({"example/widgets": [_page([_bad_node(7, _ts(7)), _node(6, _ts(6))])]})
    storage = _storage({"resume_cursor": None, "watermark": old_watermark})

    summary = _run_repo(gh, storage, full_backfill=True)

    assert summary["repos_failed"] == 1
    assert _widgets_checkpoints(storage) == [(None, expected)]


def test_failed_reservation_blocks_record_and_checkpoint(s3, monkeypatch):
    from collector.spend_state import SpendState
    from collector.storage import Storage

    spend = SpendState(s3, "lake")
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})
    agent = FakeAgent()
    storage = Storage("lake", s3)
    cfg = _cfg(["example/widgets"])
    now = "2026-06-20T00:00:00Z"
    monkeypatch.setattr(spend, "write_pending_tokens", MagicMock(side_effect=OSError))
    summary = run(cfg, gh, storage, SpendGuard(1), FakeCW(), agent, redact, now, spend_state=spend)
    assert summary["run_failed"]
    assert not any(k.startswith(("prs/", "kb/", "_checkpoints/example/")) for k in s3.objects)
    assert not agent.calls
    restarted = SpendState(s3, "lake")
    summary = run(cfg, gh, storage, SpendGuard(1), FakeCW(), agent, redact, now, spend_state=restarted)
    assert summary["collected"] == 1
    assert summary["ingestion_job_id"] == "job-9"


def test_reservation_durable_before_record_and_restart(s3, monkeypatch):
    from collector.spend_state import SpendState
    from collector.storage import Storage

    spend = SpendState(s3, "lake")
    spend.write_pending_tokens(10)
    gh = FakeGH({"example/widgets": [_page([_node(7)])]})
    storage = Storage("lake", s3)
    cfg = _cfg(["example/widgets"])
    agent = FakeAgent()
    now = "2026-06-20T00:00:00Z"
    saved = []

    def crash(*args):
        saved.append(SpendState(s3, "lake").read_pending_tokens())
        raise SystemExit

    monkeypatch.setattr(storage, "write_record", crash)
    guard = SpendGuard(1, initial_tokens=10)
    with pytest.raises(SystemExit):
        run(cfg, gh, storage, guard, FakeCW(), agent, redact, now, spend_state=spend)
    restarted = SpendState(s3, "lake")
    assert saved == [restarted.read_pending_tokens()]
    assert saved[0] > 10
    guard = SpendGuard(0.000002, initial_tokens=restarted.read_pending_tokens())
    assert run(cfg, gh, storage, guard, FakeCW(), agent, redact, now, spend_state=restarted)["halted"]
    assert not agent.calls


class InterruptedGH(PagedGH):
    """Fails when asked for the page after `pages` complete ones, like a job that runs out of time."""

    def __init__(self, nodes, pages, page_size=2):
        super().__init__(nodes, page_size)
        self.pages = pages

    def _pages(self, rest):
        for index, page in enumerate(super()._pages(rest)):
            if index == self.pages:
                raise GitHubGraphQLError("GraphQL errors: timeout")
            yield page


def _merged(number, at):
    return _node(number, updated=at) | {"mergedAt": at, "createdAt": at}


# Newest first: two PRs inside a one-month window of _NOW, then four only a 36-month window reaches.
_NOW = "2026-06-20T00:00:00Z"
_HISTORY = [
    _merged(6, _ts(10)),
    _merged(5, _ts(5)),
    _merged(4, "2026-01-10T00:00:00Z"),
    _merged(3, "2025-06-10T00:00:00Z"),
    _merged(2, "2025-03-10T00:00:00Z"),
    _merged(1, "2022-01-10T00:00:00Z"),
]


def _collect(gh, s3, months=36, full_backfill=False, now=_NOW):
    from collector.storage import Storage

    return run(
        _cfg(["example/widgets"], full_backfill=full_backfill, since_months=months),
        gh,
        Storage("lake", s3),
        SpendGuard(limit_usd=1000.0),
        FakeCW(),
        FakeAgent(),
        redact,
        now_iso=now,
        spend_state=FakeSpendState(),
    )


def _saved(s3):
    return {int(k.rsplit("/", 1)[1][:-5]) for k in s3.objects if k.startswith("prs/")}


def _checkpoint(s3):
    return json.loads(s3.objects["_checkpoints/example/widgets.json"])


# An old merge with a recent comment sits on the first page, where only the window filter drops it.
_BUMPED = [
    _merged(6, _ts(10)),
    _merged(4, _ts(8)) | {"mergedAt": "2025-01-10T00:00:00Z"},
    _merged(5, _ts(5)),
]


def test_backfill_after_interrupted_collection_starts_from_the_first_page(s3):
    _collect(InterruptedGH(_BUMPED, pages=1), s3, months=1)

    _collect(PagedGH(_BUMPED), s3, full_backfill=True)

    assert _saved(s3) == {4, 5, 6}


def test_collection_leaves_an_interrupted_backfill_where_it_was(s3):
    _collect(InterruptedGH(_HISTORY, pages=2), s3, full_backfill=True)
    assert _saved(s3) == {6, 5, 4, 3}
    newer = [_merged(8, _ts(19)), _merged(7, _ts(18)), *_HISTORY]

    summary = _collect(PagedGH(newer), s3)

    assert summary["collected"] >= 2
    assert {7, 8} <= _saved(s3)
    gh = PagedGH(newer)
    _collect(gh, s3, full_backfill=True)
    # The rest of the backfill, then the catch-up down to the newest PR it had seen.
    assert sorted(gh.requested) == [1, 2, 6, 7, 8]


def test_cursor_saved_without_a_mode_is_ignored(s3):
    s3.objects["_checkpoints/example/widgets.json"] = json.dumps(
        {"resume_cursor": "2025-01-01T00:00:00Z", "watermark": None}
    ).encode()

    _collect(PagedGH(_HISTORY), s3, full_backfill=True)

    assert _saved(s3) == {1, 2, 3, 4, 5, 6}


def test_widening_the_window_collects_older_prs(s3):
    _collect(PagedGH(_HISTORY), s3, months=1)
    assert _saved(s3) == {6, 5}

    _collect(PagedGH(_HISTORY), s3, months=36)

    assert _saved(s3) == {6, 5, 4, 3, 2}


def test_interrupted_widened_run_still_collects_older_prs_on_resume(s3):
    _collect(PagedGH(_HISTORY), s3, months=1)
    _collect(InterruptedGH(_HISTORY, pages=2), s3, months=36)
    gh = PagedGH(_HISTORY)

    _collect(gh, s3, months=36, now="2026-06-21T00:00:00Z")

    assert sorted(gh.requested) == [2]
    assert _saved(s3) == {6, 5, 4, 3, 2}
    gh = PagedGH(_HISTORY)
    _collect(gh, s3, months=36, now="2026-06-22T00:00:00Z")
    assert gh.requested == [6]


def test_widening_after_an_interruption_drops_the_cursor(s3):
    _collect(InterruptedGH(_BUMPED, pages=1), s3, months=1)

    _collect(PagedGH(_BUMPED), s3, months=36)

    assert _saved(s3) == {4, 5, 6}


def test_daily_sliding_window_does_not_rescan(s3):
    _collect(PagedGH(_HISTORY), s3, months=12)

    for day in (21, 22):
        gh = PagedGH(_HISTORY)
        _collect(gh, s3, months=12, now=f"2026-06-{day}T00:00:00Z")
        # Only the PR at the watermark is read again.
        assert gh.requested == [6]


def test_checkpoint_without_a_window_start_keeps_its_watermark(s3):
    s3.objects["_checkpoints/example/widgets.json"] = json.dumps(
        {"resume_cursor": None, "watermark": _ts(10)}
    ).encode()
    gh = PagedGH(_HISTORY)

    _collect(gh, s3, months=36)

    assert gh.requested == [6]
    gh = PagedGH(_HISTORY)
    _collect(gh, s3, months=60)
    assert sorted(gh.requested) == [1, 2, 3, 4, 5, 6]


def test_window_that_slid_past_the_watermark_moves_the_covered_start(s3):
    _collect(PagedGH(_HISTORY), s3, months=36)
    _collect(PagedGH(_HISTORY), s3, months=1, now="2026-09-20T00:00:00Z")

    gh = PagedGH(_HISTORY)
    _collect(gh, s3, months=36, now="2026-09-21T00:00:00Z")

    assert sorted(gh.requested) == [2, 3, 4, 5, 6]


def test_nothing_is_rescanned_after_a_full_backfill(s3):
    _collect(PagedGH(_HISTORY), s3, full_backfill=True)
    gh = PagedGH(_HISTORY)

    _collect(gh, s3, months=600)

    assert gh.requested == [6]


def test_widened_run_with_a_bad_pr_retries_it(s3):
    nodes = [_merged(6, _ts(10)), _bad_node(4, "2026-01-10T00:00:00Z"), _merged(3, "2025-06-10T00:00:00Z")]
    _collect(PagedGH(nodes), s3, months=1)
    _collect(PagedGH(nodes), s3, months=36)
    gh = PagedGH(nodes)

    summary = _collect(gh, s3, months=36)

    assert summary["repos_failed"] == 1
    # Only what the skipped PR's watermark covers is read again, not the whole window.
    assert sorted(gh.requested) == [4, 6]
    assert _checkpoint(s3)["watermark"] == "2026-01-10T00:00:00Z"


def test_bad_pr_without_updated_at_does_not_record_the_widened_window(s3):
    no_updated_at = _bad_node(4)
    del no_updated_at["updatedAt"]
    _collect(PagedGH(_HISTORY), s3, months=1)
    before = _checkpoint(s3)

    _collect(FakeGH({"example/widgets": [_page([_merged(6, _ts(10)), no_updated_at])]}), s3, months=36)

    assert _checkpoint(s3) == before


class BudgetGH(PagedGH):
    """Fails once `budget` pages have been served in total, across every walk of the run."""

    def __init__(self, nodes, budget, page_size=2):
        super().__init__(nodes, page_size)
        self.budget = budget

    def _pages(self, rest):
        for page in super()._pages(rest):
            if self.budget == 0:
                raise GitHubGraphQLError("GraphQL errors: timeout")
            self.budget -= 1
            yield page


def _bumped_history(number, at):
    return [n | {"updatedAt": at} if n["number"] == number else n for n in _HISTORY]


def test_resumed_backfill_collects_prs_merged_after_it_started(s3):
    _collect(InterruptedGH(_HISTORY, pages=1), s3, months=1, full_backfill=True)
    later = [_merged(10, "2026-09-15T00:00:00Z"), _merged(9, "2026-07-10T00:00:00Z"), *_HISTORY]
    # The narrow window leaves PR 9 out.
    _collect(PagedGH(later), s3, months=1, now="2026-09-20T00:00:00Z")
    assert 9 not in _saved(s3)

    _collect(PagedGH(later), s3, full_backfill=True, now="2026-09-20T00:00:00Z")

    assert _saved(s3) == {1, 2, 3, 4, 5, 6, 9, 10}


def test_resumed_backfill_collects_an_old_pr_that_moved_to_the_top(s3):
    _collect(InterruptedGH(_HISTORY, pages=1), s3, full_backfill=True)
    later = [_merged(7, _ts(18)), *_bumped_history(1, _ts(15))]
    _collect(PagedGH(later), s3)
    assert 1 not in _saved(s3)
    gh = PagedGH(later)

    _collect(gh, s3, full_backfill=True)

    assert _saved(s3) == {1, 2, 3, 4, 5, 6, 7}
    assert _checkpoint(s3)["covered_since"].startswith("0000")


def test_catch_up_stops_at_the_head_and_includes_equal_timestamps(s3):
    _collect(InterruptedGH(_HISTORY, pages=1), s3, full_backfill=True)
    # PR 7 shares the newest timestamp the first leg saw.
    gh = PagedGH([_merged(7, _ts(10)), *_HISTORY])

    _collect(gh, s3, full_backfill=True)

    assert 7 in _saved(s3)
    assert 5 not in gh.requested


@pytest.mark.parametrize("budget", [2, 3])
def test_interrupted_catch_up_is_completed_by_the_next_backfill(s3, budget):
    _collect(InterruptedGH(_HISTORY, pages=2), s3, full_backfill=True)
    moved = [_merged(number, _ts(number + 5)) for number in range(7, 12)]
    later = [*moved, *_HISTORY]
    # One page finishes the first walk, so the run fails before or during the catch-up.
    summary = _collect(BudgetGH(later, budget - 1), s3, full_backfill=True)
    assert summary["repos_failed"] == 1
    assert _checkpoint(s3)["covered_since"] is None

    summary = _collect(PagedGH(later), s3, full_backfill=True)

    assert summary["repos_failed"] == 0
    assert _saved(s3) == set(range(1, 12))
    assert _checkpoint(s3)["covered_since"].startswith("0000")
    gh = PagedGH(later)
    _collect(gh, s3, full_backfill=True)
    assert sorted(gh.requested) == list(range(1, 12))


def test_narrow_run_does_not_lose_a_pr_the_wide_run_failed_on(s3):
    recent = _ts(8)
    merged_at = {"mergedAt": "2026-01-10T00:00:00Z"}
    rest = [_merged(6, _ts(10)), _merged(3, "2025-06-10T00:00:00Z")]
    good = [_merged(4, recent) | merged_at, *rest]
    _collect(PagedGH([_bad_node(4, recent) | merged_at, *rest]), s3, months=36)
    _collect(PagedGH(good), s3, months=1)

    _collect(PagedGH(good), s3, months=36)

    assert 4 in _saved(s3)


def test_daily_runs_with_comments_on_old_merges_do_not_rescan(s3):
    nodes = list(_HISTORY)
    _collect(PagedGH(nodes), s3, months=1)
    for day in range(21, 25):
        # Yesterday's window held this merge and today's does not; a comment keeps it above the watermark.
        old = _merged(20 + day, _ts(day - 1)) | {"mergedAt": f"2026-05-{day}T12:00:00Z"}
        nodes.append(old)
        gh = PagedGH(nodes)

        _collect(gh, s3, months=1, now=f"2026-06-{day}T00:00:00Z")

        assert not {1, 2, 3, 4} & set(gh.requested)


def test_only_a_clean_backfill_clears_the_collection_cursor(s3):
    _collect(InterruptedGH(_HISTORY, pages=1), s3)
    before = _checkpoint(s3)
    assert before["resume_cursor"]
    kept = {key: before[key] for key in ("resume_cursor", "resume_since")}

    _collect(InterruptedGH(_HISTORY, pages=1), s3, full_backfill=True)
    assert kept.items() <= _checkpoint(s3).items()
    _collect(PagedGH([_bad_node(6, _ts(10))]), s3, full_backfill=True)
    assert kept.items() <= _checkpoint(s3).items()

    _collect(PagedGH(_HISTORY), s3, full_backfill=True)

    assert _checkpoint(s3)["resume_cursor"] is None
    assert _checkpoint(s3)["resume_since"] is None


def test_resumed_collection_with_nothing_below_its_cursor_starts_over(s3):
    s3.objects["_checkpoints/example/widgets.json"] = json.dumps(
        {"resume_cursor": _ts(6), "resume_since": "2000-01-01T00:00:00Z", "watermark": _ts(8)}
    ).encode()
    gh = PagedGH([_merged(8, _ts(19)), _merged(7, _ts(18)), _merged(5, _ts(5))])

    _collect(gh, s3)

    assert sorted(gh.requested) == [7, 8]
    assert _checkpoint(s3)["watermark"] == _ts(19)


def test_resumed_collection_with_an_empty_page_after_its_cursor_starts_over(s3, monkeypatch):
    from collector.storage import Storage

    write = Storage.write_checkpoint

    def die_on_final_write(self, org, repo, resume_cursor, watermark, **extra):
        if resume_cursor is None:
            raise OSError("killed")
        write(self, org, repo, resume_cursor, watermark, **extra)

    with monkeypatch.context() as patch:
        patch.setattr(Storage, "write_checkpoint", die_on_final_write)
        _collect(PagedGH([_merged(1, _ts(5))]), s3)
    assert _checkpoint(s3)["resume_cursor"] == _ts(5)

    _collect(PagedGH([_merged(2, _ts(18)), _merged(1, _ts(5))]), s3)

    assert 2 in _saved(s3)
