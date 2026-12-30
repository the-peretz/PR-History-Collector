from rules_miner.holdout import holdout_asks, split_by_date


def rec(number, merged_at, author="writer", reviews=(), threads=()):
    return {
        "number": number,
        "title": f"PR {number}",
        "author": author,
        "merged_at": merged_at,
        "reviews": [{"author": a, "state": "COMMENTED", "body": b} for a, b in reviews],
        "review_threads": [{"comments": [{"author": a, "body": b, "path": "x.py"} for a, b in threads]}]
        if threads
        else [],
    }


def test_split_by_date_boundary_and_missing():
    records = [
        rec(1, "2026-05-31T23:59:59Z"),
        rec(2, "2026-06-01T00:00:00Z"),
        rec(3, "2026-07-01T00:00:00Z"),
        rec(4, None),
    ]
    train, hold = split_by_date(records, "2026-06-01T00:00:00Z")
    assert [r["number"] for r in train] == [1]
    assert [r["number"] for r in hold] == [2, 3]


def test_split_unmerged_uses_created_at_and_drops_undated():
    early = {**rec(5, None), "created_at": "2026-01-01T00:00:00Z"}
    late = {**rec(6, None), "created_at": "2026-07-01T00:00:00Z"}
    train, hold = split_by_date([early, late, rec(7, None)], "2026-06-01")
    assert [r["number"] for r in train] == [5]
    assert [r["number"] for r in hold] == [6]


def test_split_skips_malformed_dates_with_warning(caplog):
    with caplog.at_level("WARNING"):
        train, hold = split_by_date([rec(1, "not-a-date"), rec(2, "2026-01-01T00:00:00Z")], "2026-06-01")
    assert [r["number"] for r in train] == [2] and hold == []
    assert "holdout_bad_date" in caplog.text


def test_split_by_date_accepts_date_only_cutoff():
    train, hold = split_by_date([rec(1, "2026-06-01T00:00:00Z")], "2026-06-01")
    assert train == [] and len(hold) == 1


def test_holdout_asks_drops_bots_and_author():
    record = rec(
        7,
        "2026-06-02T00:00:00Z",
        author="writer",
        reviews=[("reviewer", "add tests"), ("dependabot[bot]", "bump"), ("writer", "self note"), ("peer", "")],
        threads=[("writer", "reply"), ("github-actions[bot]", "lint"), ("editor", "update changelog")],
    )
    asks = holdout_asks([record])
    assert asks == [{"pr": 7, "ask": "add tests"}, {"pr": 7, "ask": "update changelog"}]


def test_holdout_asks_drops_authors_recorded_as_bots():
    app = {"author": "example-reviewer-app", "author_is_bot": True, "body": "app noise"}
    record = {"number": 7, "author": "writer", "reviews": [app], "review_threads": [{"comments": [app]}]}
    assert holdout_asks([record]) == []
