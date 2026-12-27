import pytest

from rules_miner.clusterer import cluster_rules


def _ask(category, rule, prs):
    return {"category": category, "rule": rule, "pr_numbers": prs}


def test_merges_same_rule_across_batches_and_dedupes_prs():
    asks = [
        _ask("testing", "Add unit tests for new routes.", [1, 2]),
        _ask("testing", "add unit tests for new routes", [2, 3, 4]),
    ]
    rules = cluster_rules(asks, min_support=3)
    assert len(rules) == 1
    assert rules[0]["support"] == 4
    assert rules[0]["evidence_prs"] == [1, 2, 3, 4]
    assert rules[0]["id"] == "testing-1"
    assert rules[0]["confidence"] == "low"


def test_drops_rules_below_min_support():
    asks = [_ask("docs", "Update the changelog", [7])]
    assert cluster_rules(asks, min_support=3) == []


def test_sorts_by_support_and_assigns_confidence():
    asks = [
        _ask("testing", "Add tests", list(range(1, 13))),  # support 12 -> high
        _ask("docs", "Update docs", list(range(1, 6))),  # support 5 -> medium
    ]
    rules = cluster_rules(asks, min_support=3)
    assert [r["confidence"] for r in rules] == ["high", "medium"]
    assert rules[0]["support"] == 12


@pytest.mark.parametrize(
    ("support", "confidence"),
    [(4, "low"), (5, "medium"), (9, "medium"), (10, "high")],
)
def test_confidence_thresholds_count_distinct_prs(support, confidence):
    prs = list(range(1, support + 1))
    asks = [_ask("testing", "Add tests", prs)]

    [rule] = cluster_rules(asks)
    assert rule["support"] == support
    assert rule["evidence_prs"] == prs
    assert rule["confidence"] == confidence

    # Another review on the same PR does not add independent evidence.
    asks.append(_ask("testing", "Add tests", [prs[0]]))
    [repeated] = cluster_rules(asks)
    assert repeated["support"] == support
    assert repeated["evidence_prs"] == prs
    assert repeated["confidence"] == confidence


def test_group_asks_has_no_floor_and_merges_exact_wording():
    from rules_miner.clusterer import group_asks

    asks = [
        _ask("docs", "Update the changelog", [7]),
        _ask("docs", "update the changelog.", [8]),
        _ask("testing", "Add tests", [1]),
    ]
    groups = sorted(group_asks(asks), key=lambda g: g["category"])
    assert groups == [
        {"category": "docs", "rule": "Update the changelog", "prs": {7, 8}},
        {"category": "testing", "rule": "Add tests", "prs": {1}},
    ]


def test_finalize_rules_applies_the_floor_sorts_and_numbers():
    from rules_miner.clusterer import finalize_rules

    groups = [
        {"category": "docs", "rule": "Small", "prs": {1}},
        {"category": "testing", "rule": "Big", "prs": set(range(1, 6))},
        {"category": "testing", "rule": "Mid", "prs": {1, 2, 3}},
    ]
    rules = finalize_rules(groups, min_support=3)
    assert [r["id"] for r in rules] == ["testing-1", "testing-2"]
    assert [r["rule"] for r in rules] == ["Big", "Mid"]
    assert rules[0]["confidence"] == "medium"
    assert rules[1]["evidence_prs"] == [1, 2, 3]


def test_cluster_rules_equals_finalize_of_group_asks():
    from rules_miner.clusterer import finalize_rules, group_asks

    asks = [_ask("testing", "Add tests", [1, 2, 3]), _ask("docs", "Docs", [4])]
    assert cluster_rules(asks, min_support=3) == finalize_rules(group_asks(asks), 3)
