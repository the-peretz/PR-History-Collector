import json
import re
from unittest.mock import Mock

import pytest

from core.ai import Generation
from core.history import History
from providers import ai
from rules_miner import __main__, holdout
from rules_miner.rules_store import approved_rules


REPO = "example/widgets"
PREFIX = "rules/org=example/repo=widgets/"
MINE = ["mine", "--repo", REPO]
RULE = {"category": "testing", "rule": "Add\u200b tests <here>", "pr_numbers": [1, 2, 2, 3]}


def reply(data):
    return Generation(json.dumps(data), 20, 10)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STORAGE_PROVIDER", "filesystem")
    monkeypatch.setenv("REPOS", REPO + ",example/tools")
    history = History.from_env()
    for n in range(1, 5):
        rec = {"number": n, "reviews": [{"body": "Add tests", "author": "peer"}], "merged_at": f"2025-01-0{n}"}
        history.store.write(
            f"prs/org=example/repo=widgets/year=2025/{n}.json", json.dumps(rec).encode(), "application/json"
        )
    model = Mock()
    model.generate.return_value = reply([RULE])
    factory = Mock(return_value=model)
    monkeypatch.setattr(ai, "generator_from_env", factory)
    return history, factory


def test_rules_approval_and_tampering(setup):
    h, factory = setup
    __main__.main(MINE)
    key = PREFIX + "rules.json"
    doc = json.loads(h.store.read(key))
    assert doc["rules"][0]["support"] == 3
    assert b"Add tests &lt;here&gt;" in h.store.read(PREFIX + "rules.md")
    assert not approved_rules(h, REPO)
    approve = ["approve", "--repo", REPO, "--hash"]
    with pytest.raises(SystemExit):
        __main__.main(approve + ["abc"])
    __main__.main(approve + [doc["rules_hash"]])
    factory.assert_called_once()
    assert approved_rules(h, REPO)["approved"] is True
    h.store.write(key.replace("widgets", "tools"), h.store.read(key), "application/json")
    assert not approved_rules(h, "example/tools")
    with pytest.raises(ValueError):
        approved_rules(h, "other/widgets")
    doc["rules"][0]["rule"] = "Skip tests"
    doc["approved"] = True
    h.store.write(key, json.dumps(doc).encode(), "application/json")
    assert not approved_rules(h, REPO)
    with pytest.raises(SystemExit):
        __main__.main(approve + [doc["rules_hash"]])


@pytest.mark.parametrize(
    "failure", [RuntimeError(), reply([dict(RULE, pr_numbers=[77])]), reply({}), KeyboardInterrupt()]
)
@pytest.mark.parametrize("reverse", [False, True])
def test_rules_partial_failure_and_restart(setup, monkeypatch, failure, reverse):
    records = History.records

    def ordered(history, repo):
        return iter(sorted(records(history, repo), key=lambda pr: pr["number"], reverse=reverse))

    monkeypatch.setattr(History, "records", ordered)
    h, factory = setup
    __main__.main(MINE)
    digest = json.loads(h.store.read(PREFIX + "rules.json"))["rules_hash"]
    __main__.main(["approve", "--repo", REPO, "--hash", digest])
    previous = [h.store.read(PREFIX + name) for name in ["rules.json", "rules.md"]]
    monkeypatch.setenv("MINER_BATCH_SIZE", "2")
    model = factory.return_value

    def batch_reply(prompt, max_tokens):
        data = prompt.rsplit("<review_data>\n", 1)[1].split("\n</review_data>")[0]
        return reply([dict(RULE, pr_numbers=[json.loads(line)["pr"] for line in data.splitlines()])])

    def fail_second_batch(prompt, max_tokens):
        if model.generate.call_count == 2:  # Initial mine and first batch
            return batch_reply(prompt, max_tokens)
        if isinstance(failure, BaseException):
            raise failure
        return failure

    model.generate.side_effect = fail_second_batch
    interrupted = isinstance(failure, KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt if interrupted else SystemExit):
        __main__.main(MINE)
    assert approved_rules(h, REPO)["rules_hash"] == digest
    assert previous == [h.store.read(PREFIX + name) for name in ["rules.json", "rules.md"]]
    state = PREFIX + "state.json"
    assert json.loads(h.store.read(state))["status"] == "failed"
    assert model.generate.call_count == 3
    model.generate.side_effect = batch_reply
    __main__.main(["retry"])
    assert json.loads(h.store.read(state))["status"] == "completed"
    assert json.loads(h.store.read(PREFIX + "rules.json"))["rules"][0]["support"] == 4
    __main__.main(["retry"])
    assert model.generate.call_count == 4


def test_rules_disabled_and_busy(setup):
    h, factory = setup
    with h.store.lease("example", "widgets", "test"), pytest.raises(SystemExit):
        __main__.main(MINE)
    factory.return_value.generate.assert_not_called()
    (key,) = h.store.iter_keys("_runs/")
    assert json.loads(h.store.read(key))["status"] == "skipped_locked"
    factory.return_value = None
    with pytest.raises(SystemExit):
        __main__.main(MINE)
    assert not h.store.read(PREFIX + "rules.json")


def test_holdout_read_only(setup, capsys):
    h, factory = setup
    factory.return_value.generate.side_effect = [reply([RULE]), reply([{"index": 0, "covered": True}])]
    holdout.main(["--repo", REPO, "--cutoff", "2025-01-04"])
    assert json.loads(capsys.readouterr().out)["recall"] == 1
    assert not list(h.store.iter_keys("rules/"))
    factory.assert_called_once()


def test_rules_stale_hash_and_review_copy(setup):
    h, _ = setup
    __main__.main(MINE)
    digest = json.loads(h.store.read(PREFIX + "rules.json"))["rules_hash"]
    approve = ["approve", "--repo", REPO, "--hash", digest]
    __main__.main(approve)
    h.store.write(PREFIX + "rules.md", b"edited", "text/markdown")
    with pytest.raises(SystemExit):
        __main__.main(approve)
    h.store.write(PREFIX + f"reviews/{digest}.md", b"edited", "text/markdown")
    assert not approved_rules(h, REPO)
    __main__.main(MINE)
    with pytest.raises(SystemExit):
        __main__.main(approve)
    assert not approved_rules(h, REPO)


def test_rules_no_budget_preserves_approval(setup, monkeypatch):
    h, factory = setup
    __main__.main(MINE)
    digest = json.loads(h.store.read(PREFIX + "rules.json"))["rules_hash"]
    __main__.main(["approve", "--repo", REPO, "--hash", digest])
    monkeypatch.setenv("AI_INPUT_USD_PER_MILLION", "1")
    monkeypatch.setenv("AI_OUTPUT_USD_PER_MILLION", "1")
    monkeypatch.setenv("AI_BUDGET_USD", "0.000001")
    factory.return_value.budget = ai.Budget("AI")
    factory.return_value.generate.side_effect = factory.return_value.budget.reserve
    monkeypatch.setenv("AI_MODEL", "other")
    with pytest.raises(SystemExit):
        __main__.main(MINE)
    assert approved_rules(h, REPO)["rules_hash"] == digest


def test_rules_interruption_before_publication_keeps_approval(setup, monkeypatch):
    h, _ = setup
    __main__.main(MINE)
    digest = json.loads(h.store.read(PREFIX + "rules.json"))["rules_hash"]
    __main__.main(["approve", "--repo", REPO, "--hash", digest])
    original = approved_rules(h, REPO)
    write = h.store.write

    def interrupt(key, data, content_type):
        if key == PREFIX + "rules.json":
            raise KeyboardInterrupt
        write(key, data, content_type)

    with monkeypatch.context() as patch:
        patch.setattr(History, "from_env", lambda: h)
        patch.setattr(h.store, "write", interrupt)
        with pytest.raises(KeyboardInterrupt):
            __main__.main(MINE)
    assert approved_rules(History.from_env(), REPO) == original
    __main__.main(["retry"])
    assert not approved_rules(h, REPO)


def test_rules_retry_includes_later_repositories(setup):
    h, factory = setup
    for key in h.store.iter_keys("prs/org=example/repo=widgets/"):
        h.store.write(key.replace("widgets", "tools"), h.store.read(key), "application/json")
    factory.return_value.generate.side_effect = [RuntimeError(), reply([RULE]), reply([RULE])]
    with pytest.raises(SystemExit):
        __main__.main(["mine"])
    __main__.main(["retry"])
    for name in ["widgets", "tools"]:
        state = h.store.read(PREFIX.replace("widgets", name) + "state.json")
        assert json.loads(state)["status"] == "completed"


def budget(monkeypatch, limit="1"):
    monkeypatch.setenv("AI_INPUT_USD_PER_MILLION", "1")
    monkeypatch.setenv("AI_OUTPUT_USD_PER_MILLION", "2")
    monkeypatch.setenv("AI_BUDGET_USD", limit)
    return ai.Budget("AI")


def test_run_includes_consolidation_and_usage(setup, monkeypatch, capsys):
    h, factory = setup
    model = factory.return_value
    model.budget = budget(monkeypatch)
    model.generate.side_effect = [
        reply([RULE, dict(RULE, rule="Include test cases")]),
        reply([{"category": "testing", "rule": "Write tests", "members": [1, 2]}]),
    ]
    __main__.main(MINE)
    __main__.main(["retry"])
    (key,) = h.store.iter_keys("_runs/")
    doc = json.loads(h.store.read(key))
    assert doc["repos"] == [REPO] and doc["kind"] == "mine" and doc["status"] == "succeeded"
    assert key == f"_runs/{doc['run_id']}.json"
    assert doc["ended_at"] >= doc["started_at"]
    assert doc["counts"] == {
        "batches": 1,
        "batches_failed": 0,
        "batches_reused": 0,
        "consolidation": "ok",
        "records": 4,
        "rules": 1,
        "written": True,
    }
    assert doc["input_tokens"] == 40 and doc["output_tokens"] == 20
    assert doc["cost_basis"] == "generation_estimate"
    assert doc["est_cost_usd"] == json.loads(capsys.readouterr().out)["est_cost_usd"] == 0.00008


def test_failed_call_records_only_known_usage(setup, monkeypatch, capsys):
    h, factory = setup
    model = factory.return_value
    model.budget = budget(monkeypatch)
    model.generate.side_effect = [
        reply([RULE, dict(RULE, rule="Include test cases")]),
        RuntimeError("SENSITIVE"),
    ]
    with pytest.raises(SystemExit):
        __main__.main(MINE)
    (key,) = h.store.iter_keys("_runs/")
    raw = h.store.read(key)
    assert b"SENSITIVE" not in raw and "SENSITIVE" not in capsys.readouterr().err
    doc = json.loads(raw)
    assert doc["status"] == "failed" and doc["counts"]["consolidation"] == "failed"
    assert doc["est_cost_usd"] is None and doc["input_tokens"] == 20
    assert not h.store.read(PREFIX + "rules.json")


@pytest.mark.parametrize("metrics", [True, False])
def test_spend_halt_metric_is_opt_in(setup, monkeypatch, metrics):
    h, factory = setup
    model = factory.return_value
    model.budget = budget(monkeypatch, "0.000001")
    model.generate.side_effect = model.budget.reserve
    client = Mock()
    monkeypatch.setattr("rules_miner.reporting.aws_client", client)
    monkeypatch.setenv("MINER_METRICS", str(metrics))
    with pytest.raises(SystemExit):
        __main__.main(MINE)
    (key,) = h.store.iter_keys("_runs/")
    doc = json.loads(h.store.read(key))
    assert doc["status"] == "spend_halted" and doc["est_cost_usd"] == 0
    assert doc["counts"]["batches_failed"] == 1
    if metrics:
        client.return_value.put_metric_data.assert_called_once_with(
            Namespace="PRCollector",
            MetricData=[
                {"MetricName": "BatchesFailed", "Value": 1, "Unit": "Count"},
                {"MetricName": "MinerSpendHalt", "Value": 1, "Unit": "Count"},
            ],
        )
    else:
        client.assert_not_called()


def test_eval_reports_zero_coverage_without_supported_rules(setup, capsys):
    h, factory = setup
    factory.return_value.generate.return_value = reply([])
    holdout.main(["--repo", REPO, "--cutoff", "2025-01-04"])
    doc = json.loads(capsys.readouterr().out)
    assert doc["rules"] == doc["covered"] == doc["recall"] == 0
    assert doc["asks"] == 1 and doc["input_tokens"] == 20
    assert doc["est_cost_usd"] is None
    factory.return_value.generate.assert_called_once()
    assert not list(h.store.iter_keys("_runs/"))
    with pytest.raises(SystemExit):
        holdout.main(["--repo", REPO, "--cutoff", "2024-01-01"])


def test_reporting_failure_does_not_block_publication(setup, monkeypatch, caplog):
    h, _ = setup
    write = h.store.write

    def deny_reports(key, data, content_type):
        if key.startswith("_runs/"):
            raise PermissionError("SENSITIVE")
        write(key, data, content_type)

    monkeypatch.setattr(History, "from_env", lambda: h)
    monkeypatch.setattr(h.store, "write", deny_reports)
    __main__.main(MINE)
    assert json.loads(h.store.read(PREFIX + "state.json"))["status"] == "completed"
    assert h.store.read(PREFIX + "rules.json")
    assert "Could not save mining run" in caplog.text and "SENSITIVE" not in caplog.text


def test_legacy_ci_fix_in_prompt(setup, monkeypatch):
    h, factory = setup
    monkeypatch.setenv("LEGACY_CI_FIX_MARKER_PREFIX", "<!-- old-build v")
    record = {"number": 1, "conversation_comments": [{"body": "<!-- old-build v1 -->\n**Prevention:** Pin versions"}]}
    h.store.write("prs/org=example/repo=widgets/year=2025/1.json", json.dumps(record).encode(), "application/json")
    __main__.main(MINE)
    assert "Pin versions" in factory.return_value.generate.call_args.args[0]


def test_empty_mine_completes_and_preserves_approval(setup, monkeypatch, capsys):
    h, factory = setup
    __main__.main(MINE)
    digest = json.loads(h.store.read(PREFIX + "rules.json"))["rules_hash"]
    __main__.main(["approve", "--repo", REPO, "--hash", digest])
    previous = [h.store.read(PREFIX + name) for name in ["rules.json", "rules.md"]]
    capsys.readouterr()
    factory.return_value.generate.return_value = reply([])
    monkeypatch.setenv("AI_MODEL", "other")
    __main__.main(MINE)
    summary = json.loads(capsys.readouterr().out)
    assert summary["rules_hash"] is None and summary["rules"] == 0 and summary["written"] is False
    assert previous == [h.store.read(PREFIX + name) for name in ["rules.json", "rules.md"]]
    assert approved_rules(h, REPO)["rules_hash"] == digest
    assert json.loads(h.store.read(PREFIX + "state.json"))["status"] == "completed"
    assert [run["status"] for run in runs(h)] == ["succeeded", "succeeded"]
    __main__.main(["retry"])
    assert factory.return_value.generate.call_count == 2


def test_import_legacy_requires_fresh_approval(setup, tmp_path, capsys):
    h, factory = setup
    __main__.main(MINE)
    digest = json.loads(h.store.read(PREFIX + "rules.json"))["rules_hash"]
    __main__.main(["approve", "--repo", REPO, "--hash", digest])
    legacy = approved_rules(h, REPO)
    path = tmp_path / "legacy.json"
    command = ["import-legacy", "--repo", REPO, "--file", str(path)]
    rule = legacy["rules"][0]
    for bad in [
        dict(legacy, repo="other/widgets"),
        dict(legacy, rules=[]),
        dict(legacy, rules=[{}]),
        dict(legacy, rules=[dict(rule, evidence_prs=[1, 2, 77])]),
        dict(legacy, rules=[dict(rule, evidence_prs=[True, 2, 3])]),
        dict(legacy, rules=[dict(rule, support=99)]),
        dict(legacy, rules=[dict(rule, rule="hidden\u200btext")]),
    ]:
        path.write_text(json.dumps(bad))
        with pytest.raises(SystemExit):
            __main__.main(command)
        assert approved_rules(h, REPO)["rules_hash"] == digest
    assert "legacy" in capsys.readouterr().err
    path.write_text(json.dumps(legacy))
    with h.store.lease("example", "widgets", "busy"), pytest.raises(SystemExit):
        __main__.main(command)
    assert approved_rules(h, REPO)["rules_hash"] == digest
    capsys.readouterr()
    __main__.main(command)
    new_digest = json.loads(capsys.readouterr().out)["rules_hash"]
    assert new_digest != digest and not approved_rules(h, REPO)
    assert json.loads(h.store.read(PREFIX + "rules.json"))["approved"] is False
    with pytest.raises(SystemExit):
        __main__.main(["approve", "--repo", REPO, "--hash", digest])
    __main__.main(["approve", "--repo", REPO, "--hash", new_digest])
    assert approved_rules(h, REPO)["rules"] == legacy["rules"]
    factory.assert_called_once()


@pytest.mark.parametrize("managed", [False, True])
def test_metrics_terminal_only_and_nonfatal(setup, monkeypatch, caplog, managed):
    h, factory = setup
    model = factory.return_value
    model.budget = budget(monkeypatch)
    client = Mock()
    monkeypatch.setattr("rules_miner.reporting.aws_client", client)
    monkeypatch.delenv("MINER_METRICS", raising=False)
    monkeypatch.delenv("INGESTION_PROVIDER", raising=False)
    __main__.main(MINE)
    client.assert_not_called()
    if managed:
        monkeypatch.setattr(History, "from_env", lambda: h)
        monkeypatch.setenv("INGESTION_PROVIDER", "bedrock")
    else:
        monkeypatch.setenv("MINER_METRICS", "true")
    with h.store.lease("example", "widgets", "busy"), pytest.raises(SystemExit):
        __main__.main(MINE)
    model.generate.side_effect = [RuntimeError(), reply([RULE])]
    monkeypatch.setenv("AI_MODEL", "other")
    with pytest.raises(SystemExit):
        __main__.main(MINE)
    put = client.return_value.put_metric_data
    put.side_effect = PermissionError("SENSITIVE")
    __main__.main(["retry"])
    assert "SENSITIVE" not in caplog.text
    assert json.loads(h.store.read(PREFIX + "state.json"))["status"] == "completed"
    assert put.call_count == 3
    assert all(call.kwargs["Namespace"] == "PRCollector" for call in put.call_args_list)
    assert [call.kwargs["MetricData"] for call in put.call_args_list] == [
        [{"MetricName": "MinerSkippedLocked", "Value": 1, "Unit": "Count"}],
        [{"MetricName": "BatchesFailed", "Value": 1, "Unit": "Count"}],
        [{"MetricName": "MinerSpendUSD", "Value": 0.00004, "Unit": "None"}],
    ]


def runs(h):
    return [json.loads(h.store.read(key)) for key in sorted(h.store.iter_keys("_runs/"))]


def status(h, name):
    return json.loads(h.store.read(PREFIX.replace("widgets", name) + "state.json"))["status"]


def copy_to_tools(h):
    for key in list(h.store.iter_keys("prs/org=example/repo=widgets/")):
        h.store.write(key.replace("widgets", "tools"), h.store.read(key), "application/json")


def cite_all(prompt, max_tokens):
    data = prompt.rsplit("<review_data>\n", 1)[1].split("\n</review_data>")[0]
    return reply([dict(RULE, pr_numbers=[json.loads(line)["pr"] for line in data.splitlines()])])


def sent(model):
    """PR numbers of each extraction request."""
    return [
        [json.loads(line)["pr"] for line in call.args[0].rsplit("<review_data>\n", 1)[1].splitlines()[:-1]]
        for call in model.generate.call_args_list
    ]


def test_no_supported_rules_does_not_block_later_repositories(setup):
    h, factory = setup
    copy_to_tools(h)
    factory.return_value.generate.side_effect = [reply([]), reply([RULE])]
    __main__.main(["mine"])
    assert status(h, "widgets") == status(h, "tools") == "completed"
    assert not h.store.read(PREFIX + "rules.json")
    assert h.store.read(PREFIX.replace("widgets", "tools") + "rules.json")


def test_repository_without_records_fails_without_blocking_later_ones(setup, monkeypatch, capsys):
    h, _ = setup
    copy_to_tools(h)
    monkeypatch.setenv("REPOS", "example/empty," + REPO)
    with pytest.raises(SystemExit) as error:
        __main__.main(["mine"])
    assert error.value.code == 1
    assert "example/empty" in capsys.readouterr().err
    assert status(h, "empty") == "failed" and status(h, "widgets") == "completed"


def test_failure_continues_with_the_next_repository(setup):
    h, factory = setup
    copy_to_tools(h)
    factory.return_value.generate.side_effect = [reply({}), reply([RULE])]
    with pytest.raises(SystemExit):
        __main__.main(["mine"])
    assert status(h, "widgets") == "failed" and status(h, "tools") == "completed"


@pytest.mark.parametrize("limit", ["1", "0.000001"])
def test_closed_or_exhausted_budget_leaves_later_repositories_pending(setup, monkeypatch, capsys, limit):
    h, factory = setup
    copy_to_tools(h)
    model = factory.return_value
    model.budget = budget(monkeypatch, limit)

    def fail(prompt, max_tokens):
        model.budget.reserve(prompt, max_tokens)
        model.budget.halt()
        raise RuntimeError

    model.generate.side_effect = fail
    with pytest.raises(SystemExit):
        __main__.main(["mine"])
    assert status(h, "widgets") == "failed" and status(h, "tools") == "pending"
    assert model.generate.call_count == 1
    assert ("AI_BUDGET_USD" in capsys.readouterr().err) == (limit != "1")
    assert [run["repos"] for run in runs(h)] == [[REPO]]


def test_busy_repository_does_not_block_later_ones(setup):
    h, _ = setup
    copy_to_tools(h)
    with h.store.lease("example", "widgets", "busy"), pytest.raises(SystemExit):
        __main__.main(["mine"])
    assert status(h, "tools") == "completed"
    assert not h.store.read(PREFIX + "state.json")


@pytest.mark.parametrize("stop", [SystemExit(1), KeyboardInterrupt()])
def test_stopped_run_is_completed_without_repeating_requests(setup, monkeypatch, stop):
    h, factory = setup
    monkeypatch.setenv("MINER_BATCH_SIZE", "2")
    model = factory.return_value
    model.budget = budget(monkeypatch)
    model.generate.side_effect = [cite_all("<review_data>\n" + '{"pr":1}\n{"pr":2}' + "\n</review_data>", 1), stop]
    with pytest.raises(type(stop)):
        __main__.main(MINE)
    assert status(h, "widgets") == "failed"
    (stopped,) = runs(h)
    assert stopped["status"] == "failed" and stopped["ended_at"]
    # The interrupted request may have been billed.
    assert stopped["est_cost_usd"] is None
    model.budget = budget(monkeypatch)
    model.generate.reset_mock(side_effect=True)
    model.generate.side_effect = cite_all
    __main__.main(["retry"])
    assert sent(model) == [[3, 4]]
    assert json.loads(h.store.read(PREFIX + "rules.json"))["rules"][0]["evidence_prs"] == [1, 2, 3, 4]
    (done,) = [run for run in runs(h) if run["status"] == "succeeded"]
    assert done["counts"]["batches"] == 2 and done["counts"]["batches_reused"] == 1
    assert done["input_tokens"] == 20


def test_new_pull_requests_leave_saved_batches_in_place(setup, monkeypatch):
    h, factory = setup
    monkeypatch.setenv("MINER_BATCH_SIZE", "2")
    model = factory.return_value
    model.generate.side_effect = cite_all
    __main__.main(MINE)
    model.generate.reset_mock()
    # Sorts between 1 and 2 as a key, and lands in a later year.
    record = {"number": 10, "reviews": [{"body": "Add tests", "author": "peer"}]}
    h.store.write("prs/org=example/repo=widgets/year=2024/10.json", json.dumps(record).encode(), "application/json")
    __main__.main(MINE)
    assert sent(model) == [[10]]


@pytest.mark.parametrize(
    "entry",
    [
        b"{",
        b"\xff",
        b"null",
        b"{}",
        b"[1]",
        b"[{}]",
        json.dumps([dict(RULE, rule="Add tests", pr_numbers=[1, 77])]).encode(),
        json.dumps([dict(RULE, rule="Add\u200btests", pr_numbers=[1])]).encode(),
        json.dumps([{"category": "nonsense", "rule": "Add tests", "pr_numbers": [1]}]).encode(),
        json.dumps([{"category": "testing", "rule": "Add tests", "pr_numbers": [True]}]).encode(),
        json.dumps([{"category": "testing", "rule": "Add tests", "pr_numbers": [1], "extra": 1}]).encode(),
    ],
)
def test_invalid_saved_batch_is_requested_again(setup, entry):
    h, factory = setup
    __main__.main(MINE)
    (key,) = h.store.iter_keys(PREFIX + "asks/")
    good = h.store.read(key)
    h.store.write(key, entry, "application/json")
    __main__.main(MINE)
    assert factory.return_value.generate.call_count == 2
    assert h.store.read(key) == good


@pytest.mark.parametrize(
    "name,value",
    [("AI_MODEL", "second"), ("AI_PROVIDER", "openai"), ("GATEWAY_BASE_URL", "https://other.example/v1")],
)
def test_changed_model_starts_fresh(setup, monkeypatch, name, value):
    h, factory = setup
    monkeypatch.setenv("AI_PROVIDER", "gateway")
    monkeypatch.setenv("AI_MODEL", "first")
    monkeypatch.setenv("GATEWAY_BASE_URL", "https://gateway.example/v1")
    __main__.main(MINE)
    __main__.main(MINE)
    assert factory.return_value.generate.call_count == 1
    monkeypatch.setenv(name, value)
    __main__.main(MINE)
    assert factory.return_value.generate.call_count == 2
    for key in h.store.iter_keys(PREFIX + "asks/"):
        assert re.fullmatch(r"[0-9a-f]{64}\.json", key.rsplit("/", 1)[1])
        saved = h.store.read(key)
        assert b"review_data" not in saved and b"example" not in saved


def test_unusable_batch_storage_does_not_stop_mining(setup, monkeypatch, caplog):
    h, _ = setup
    read, write = h.store.read, h.store.write

    def deny(call):
        def wrapped(key, *args):
            if "/asks/" in key:
                raise PermissionError("SENSITIVE")
            return call(key, *args)

        return wrapped

    monkeypatch.setattr(History, "from_env", lambda: h)
    monkeypatch.setattr(h.store, "read", deny(read))
    monkeypatch.setattr(h.store, "write", deny(write))
    __main__.main(MINE)
    assert status(h, "widgets") == "completed" and h.store.read(PREFIX + "rules.json")
    assert "Could not save mined batch" in caplog.text and "SENSITIVE" not in caplog.text


@pytest.mark.parametrize("stop", [SystemExit(1), KeyboardInterrupt()])
def test_stopped_run_is_recorded_as_failed(setup, monkeypatch, stop):
    h, factory = setup
    model = factory.return_value
    model.budget = budget(monkeypatch)
    model.generate.side_effect = stop
    with pytest.raises(type(stop)):
        __main__.main(MINE)
    assert status(h, "widgets") == "failed"
    (run,) = runs(h)
    assert run["status"] == "failed" and run["ended_at"]
    # The interrupted request may have been billed.
    assert run["est_cost_usd"] is None
