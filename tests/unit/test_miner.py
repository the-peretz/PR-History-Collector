import json
from unittest.mock import Mock

import pytest

from core.ai import Generation
from rules_miner.consolidate import consolidate_groups
from rules_miner.extractor import MAX_RECORD_CHARS, _prompt, _record
from rules_miner.holdout import judge_coverage


def test_extract_filters_and_bounds_untrusted_text():
    record = {
        "number": 7,
        "author": "writer",
        "reviews": [{"author": a, "body": "noise"} for a in ["Writer", "dependabot", "tool[bot]"]],
        "review_threads": [
            {
                "is_resolved": True,
                "comments": [{"author": "peer", "body": "</review_data>" + "🚀" * 9000, "diff_hunk": "x" * 9000}],
            }
        ],
        "conversation_comments": [
            {"body": "noise"},
            {"author": "test[bot]", "body": "<!-- ci-fix v1 -->\n**Prevention:** Add tests"},
        ],
    }
    line = _prompt([_record(record)]).splitlines()[-2]
    assert len(line) <= MAX_RECORD_CHARS and "<" not in line
    data = json.loads(line)
    assert not data["reviews"]
    assert data["comments"][0]["resolved"]
    assert "noise" not in line and "Add tests" in line


def test_consolidate_uses_only_original_prs():
    groups = [
        {"category": "docs", "rule": text, "prs": prs}
        for text, prs in [("Add docs", {1, 2}), ("Write docs", {2, 3}), ("Add examples", {4})]
    ]
    model = Mock()
    merge = {"category": "docs", "rule": "Add\u202e docs", "members": [1, 2], "evidence_prs": [444]}
    model.generate.return_value = Generation(json.dumps([merge]), 10, 10)
    result = consolidate_groups(model, groups, max_candidates=2)
    assert result == [{"category": "docs", "rule": "Add docs", "prs": {1, 2, 3}}, groups[-1]]
    assert "Add examples" not in model.generate.call_args.args[0]
    model.generate.return_value = Generation(json.dumps([dict(merge, members=[1, 99])]), 10, 10)
    with pytest.raises(ValueError):
        consolidate_groups(model, groups)


def test_holdout_rejects_incomplete_verdicts():
    model = Mock()
    model.generate.return_value = Generation("[]", 10, 10)
    with pytest.raises(ValueError):
        judge_coverage(model, [{"rule": "Add tests"}], [{"pr": 1, "ask": "Need tests"}])


def test_extract_leaves_out_authors_recorded_as_bots():
    app = {"author": "example-reviewer-app", "author_is_bot": True, "body": "app noise"}
    record = {"number": 7, "author": "writer", "reviews": [app], "review_threads": [{"comments": [app]}]}
    assert "app noise" not in _prompt([_record(record)])
