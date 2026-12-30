import copy
import json
import re

from collector.kb_doc import MAX_DOC_CHARS, render_kb_document
from collector.queries import PR_PAGE_QUERY
from collector.records import HUNK_MAX_CHARS, HUNK_TRUNCATION_MARKER, build_record, estimate_embedding_tokens
from collector.redact import redact
from core.contracts import PartialDiff

NODE = {
    "number": 7,
    "title": "Add feature",
    "body": "does X",
    "state": "MERGED",
    "mergedAt": "2026-01-01T00:00:00Z",
    "createdAt": "2025-12-30T00:00:00Z",
    "updatedAt": "2026-01-02T00:00:00Z",
    "author": {"login": "alice"},
    "labels": {"nodes": [{"name": "enhancement"}]},
    "files": {"nodes": [{"path": "a.py", "additions": 3, "deletions": 1}]},
    "commits": {"nodes": [{"commit": {"message": "wip"}}]},
    "reviewThreads": {
        "nodes": [
            {
                "isResolved": True,
                "comments": {
                    "nodes": [
                        {
                            "author": {"login": "bob"},
                            "body": "fix this",
                            "path": "a.py",
                            "diffHunk": "@@ -1,2 +1,3 @@\n+x = 1",
                            "line": 3,
                            "originalLine": 2,
                            "createdAt": "2026-01-01T12:00:00Z",
                            "outdated": False,
                        }
                    ]
                },
            }
        ]
    },
    "reviews": {"nodes": [{"author": {"login": "bob"}, "state": "CHANGES_REQUESTED", "body": "no"}]},
    "reviewRequests": {
        "nodes": [
            {"requestedReviewer": {"__typename": "User", "login": "carol"}},
            {"requestedReviewer": {"__typename": "Team", "name": "platform"}},
        ]
    },
    "closingIssuesReferences": {"nodes": [{"number": 42, "title": "bug"}]},
    "comments": {
        "totalCount": 1,
        "nodes": [{"author": {"login": "dev"}, "body": "thanks", "createdAt": "2026-11-03T10:00:00Z"}],
    },
    "latestStatus": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
}

RECORD_KEYS = {
    "number",
    "title",
    "body",
    "author",
    "author_is_bot",
    "state",
    "merged_at",
    "created_at",
    "updated_at",
    "labels",
    "files",
    "commit_messages",
    "review_threads",
    "reviews",
    "conversation_comments",
    "review_requests",
    "linked_issues",
    "check_state",
    "diff",
    "diff_unavailable",
    "truncated",
    "redaction_count",
}


def test_build_record_maps_fields_and_redacts():
    diff = "key AKIA" "IOSFODNN7EXAMPLE"
    rec = build_record(NODE, diff, redact)
    assert set(rec) == RECORD_KEYS
    assert rec["number"] == 7
    assert rec["author"] == "alice"
    assert rec["updated_at"] == "2026-01-02T00:00:00Z"
    assert rec["labels"] == ["enhancement"]
    assert rec["files"][0]["path"] == "a.py"
    assert rec["commit_messages"] == ["wip"]
    assert rec["review_threads"][0]["is_resolved"] is True
    assert rec["review_threads"][0]["comments"][0]["author"] == "bob"
    assert rec["reviews"][0]["state"] == "CHANGES_REQUESTED"
    assert rec["review_requests"] == ["carol", "platform"]
    assert rec["linked_issues"][0]["number"] == 42
    assert rec["check_state"] == "SUCCESS"
    assert "AKIA" not in rec["diff"]
    assert rec["redaction_count"] == 1


def test_build_record_handles_missing_optionals():
    node = {
        "number": 1,
        "title": "t",
        "body": None,
        "state": "OPEN",
        "mergedAt": None,
        "createdAt": "x",
        "updatedAt": "x",
        "author": None,
        "labels": {"nodes": []},
        "files": {"nodes": []},
        "commits": {"nodes": []},
        "reviewThreads": {"nodes": []},
        "reviews": {"nodes": []},
        "reviewRequests": {"nodes": []},
        "closingIssuesReferences": {"nodes": []},
        "latestStatus": {"nodes": []},
    }
    rec = build_record(node, "", redact)
    assert rec["author"] is None
    assert rec["check_state"] is None
    assert rec["body"] == ""
    assert rec["review_requests"] == []
    assert rec["linked_issues"] == []


def test_unknown_reviewer_shape_is_skipped():
    """A requestedReviewer with neither login nor name (e.g. Mannequin) must be skipped."""
    node = copy.deepcopy(NODE)
    node["reviewRequests"]["nodes"].append({"requestedReviewer": {"__typename": "Mannequin"}})
    rec = build_record(node, "", redact)
    assert None not in rec["review_requests"]
    assert rec["review_requests"] == ["carol", "platform"]


def test_author_without_login_key_returns_none():
    """An author dict that has no 'login' key must return None instead of KeyError."""
    node = copy.deepcopy(NODE)
    node["author"] = {"__typename": "Bot"}  # no 'login' key
    rec = build_record(node, "", redact)
    assert rec["author"] is None


def test_token_estimate_includes_review_bodies():
    """The estimate must grow when review bodies are non-empty."""
    node_no_review_body = copy.deepcopy(NODE)
    node_no_review_body["reviews"]["nodes"] = [{"author": {"login": "bob"}, "state": "APPROVED", "body": ""}]

    node_with_review_body = copy.deepcopy(NODE)
    long_body = "A" * 400
    node_with_review_body["reviews"]["nodes"] = [{"author": {"login": "bob"}, "state": "APPROVED", "body": long_body}]

    rec_without = build_record(node_no_review_body, "", redact)
    rec_with = build_record(node_with_review_body, "", redact)
    tokens_without = estimate_embedding_tokens("example", "widgets", rec_without)
    tokens_with = estimate_embedding_tokens("example", "widgets", rec_with)
    assert tokens_with >= tokens_without + 100


def test_token_estimate_is_bounded_by_document_cap():
    """Bedrock embeds the rendered document, which render_kb_document caps at MAX_DOC_CHARS."""
    node = copy.deepcopy(NODE)
    node["reviews"]["nodes"] = [
        {"author": {"login": "bob"}, "state": "COMMENTED", "body": "x" * 10_001} for _ in range(120)
    ]
    rec = build_record(node, "d" * 500_000, redact)
    raw_tokens = sum(len(r["body"]) for r in rec["reviews"]) // 4
    tokens = estimate_embedding_tokens("example", "widgets", rec)
    assert tokens == len(render_kb_document("example", "widgets", rec)) // 4
    assert MAX_DOC_CHARS // 4 <= tokens <= (MAX_DOC_CHARS + 300) // 4
    assert tokens < raw_tokens


PATH_SECRET = "ghp_" "Q1w2E3r4T5y6U7i8O9p0aSdFgHjKlZxCvBnM"
TEAM_SECRET = "ghp_" "Z9y8X7w6V5u4T3s2R1q0PoNmLkJiHgFeDcBa"


def _leaky_node():
    node = copy.deepcopy(NODE)
    node["title"] = "Fix login ghp_" "abcdefghijklmnopqrstuvwxyz0123456789"
    node["body"] = "temp creds: aws_secret_access_key=wJal" "rXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    node["commits"]["nodes"] = [{"commit": {"message": "rotate key AKIA" "IOSFODNN7EXAMPLE"}}]
    node["reviews"]["nodes"][0]["body"] = "do not commit xoxb-" "1234567890-abcdefghijklmnop"
    node["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["body"] = 'password="hunter2.secret"'
    node["closingIssuesReferences"]["nodes"] = [{"number": 42, "title": "leaked AKIA" "IOSFODNN7EXAMPLE"}]
    node["files"]["nodes"] = [{"path": f"cfg/{PATH_SECRET}.txt", "additions": 1, "deletions": 0}]
    node["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["path"] = f"p/{PATH_SECRET}"
    node["labels"]["nodes"] = [{"name": "lbl AKIA" "IOSFODNN7EXAMPLE"}]
    node["reviewRequests"]["nodes"][1]["requestedReviewer"]["name"] = f"team {TEAM_SECRET}"
    return node


def test_build_record_redacts_every_free_text_field():
    rec = build_record(_leaky_node(), "", redact)
    blob = json.dumps(rec)
    doc = render_kb_document("example", "widgets", rec)
    for secret in [
        "ghp_" "abcdefghij",
        "wJal" "rXUtnFEMI",
        "AKIA" "IOSFODNN7EXAMPLE",
        "xoxb-" "1234567890",
        "hunter2.secret",
        PATH_SECRET,
        TEAM_SECRET,
    ]:
        assert secret not in blob
        assert secret not in doc
    assert rec["redaction_count"] == 10


NON_FREE_TEXT_LEAVES = {
    "state": "PR state enum (OPEN, MERGED, CLOSED), stored as-is",
    "mergedAt": "timestamp, stored as-is",
    "createdAt": "timestamp, stored as-is",
    "updatedAt": "timestamp, stored as-is",
    "comments.nodes[].createdAt": "timestamp, stored as created_at",
    "reviewThreads.nodes[].comments.nodes[].createdAt": "timestamp, stored as created_at",
    "reviews.nodes[].state": "review state enum, stored as-is",
    "latestStatus.nodes[].commit.statusCheckRollup.state": "status enum, stored as check_state",
    "reviewRequests.nodes[].requestedReviewer.__typename": "GraphQL type name enum, never stored",
}


def _plant_string_leaves(obj, path, planted):
    if isinstance(obj, dict):
        return {k: _plant_string_leaves(v, f"{path}.{k}" if path else k, planted) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_plant_string_leaves(v, f"{path}[]", planted) for v in obj]
    if isinstance(obj, str) and path not in NON_FREE_TEXT_LEAVES:
        secret = f"ghp_{len(planted):036d}"
        planted.append((path, secret))
        return f"{obj} {secret}"
    return obj


def test_every_string_leaf_is_redacted_generic():
    planted = []
    node = _plant_string_leaves(copy.deepcopy(NODE), "", planted)
    diff_secret = f"ghp_{len(planted):036d}"
    planted.append(("diff", diff_secret))
    rec = build_record(node, f"+ {diff_secret}", redact)
    blob = json.dumps(rec)
    doc = render_kb_document("example", "widgets", rec)
    assert len(planted) >= 15  # the walker really reached the fixture
    for path, secret in planted:
        assert secret not in blob, f"{path} reached the record unredacted"
        assert secret not in doc, f"{path} reached the rendered document unredacted"
    assert rec["redaction_count"] == len(planted)


def test_build_record_marks_diff_unavailable():
    rec = build_record(NODE, "ignored", redact, diff_unavailable=True)
    assert rec["diff"] == "" and rec["diff_unavailable"] is True
    rec2 = build_record(NODE, "diff --git", redact)
    assert rec2["diff_unavailable"] is False


def test_build_record_flags_truncated_connections():
    node = copy.deepcopy(NODE)
    node["files"]["totalCount"] = 250
    node["reviewThreads"]["totalCount"] = 1
    node["reviewThreads"]["nodes"][0]["comments"]["totalCount"] = 80
    rec = build_record(node, "", redact)
    assert rec["truncated"] == ["files", "review_comments"]
    assert build_record(NODE, "", redact)["truncated"] == []


def test_pr_page_query_pages_smaller_and_counts_connections():
    """totalCount on each connection lets build_record flag truncation; first:10 lowers GraphQL timeout risk."""
    assert "pullRequests(first:10," in PR_PAGE_QUERY
    assert "pullRequests(first:25" not in PR_PAGE_QUERY
    for connection in [
        "files(first:100)",
        "commits(first:100)",
        "reviewThreads(first:50)",
        "comments(first:50)",
        "reviews(first:50)",
    ]:
        assert re.search(re.escape(connection) + r"\s*\{\s*totalCount\b", PR_PAGE_QUERY), connection


def _node_with_comments(comments: dict) -> dict:
    node = copy.deepcopy(NODE)
    node["comments"] = comments
    return node


def test_conversation_comments_stored_and_redacted():
    secret = "ghp_" "abcdefghijklmnopqrstuvwxyz0123456789"
    node = _node_with_comments(
        {
            "totalCount": 1,
            "nodes": [{"author": {"login": "dev"}, "body": f"token {secret}", "createdAt": "2026-11-03T10:00:00Z"}],
        }
    )
    rec = build_record(node, "", redact)
    comment = rec["conversation_comments"][0]
    assert comment["author"] == "dev"
    assert secret not in comment["body"]
    assert comment["created_at"] == "2026-11-03T10:00:00Z"


def test_ci_fix_marker_survives_redaction():
    body = "<!-- ci-fix v1 -->\n### CI fix: lint"
    node = _node_with_comments(
        {"totalCount": 1, "nodes": [{"author": {"login": "dev"}, "body": body, "createdAt": None}]}
    )
    rec = build_record(node, "", redact)
    assert rec["conversation_comments"][0]["body"].startswith("<!-- ci-fix v1 -->")
    assert rec["conversation_comments"][0]["created_at"] is None


def test_full_ci_fix_template_survives_redaction_unchanged():
    body = (
        "<!-- ci-fix v1 -->\n### CI fix: lint\n\n**Failure:**\n~~~\nE501 line too long (120 > 100)\n~~~\n"
        "**Root cause:** ruff line-length was lowered.\n"
        "**Fix:** reformatted src/app.py with ruff format (0123456789abcdef0123456789abcdef01234567)\n"
        "**Verified:** uv run ruff check . passes locally\n"
        "**Prevention:** Run `ruff format` after changing ruff settings."
    )
    node = _node_with_comments(
        {"totalCount": 1, "nodes": [{"author": {"login": "dev"}, "body": body, "createdAt": None}]}
    )
    rec = build_record(node, "", redact)
    assert rec["conversation_comments"][0]["body"] == body


def test_conversation_comments_truncated():
    nodes = [{"author": {"login": "dev"}, "body": "x", "createdAt": None}] * 50
    rec = build_record(_node_with_comments({"totalCount": 60, "nodes": nodes}), "", redact)
    assert "conversation_comments" in rec["truncated"]
    assert len(rec["conversation_comments"]) == 50


def test_node_without_comments_connection():
    node = copy.deepcopy(NODE)
    del node["comments"]
    rec = build_record(node, "", redact)
    assert rec["conversation_comments"] == []
    assert "conversation_comments" not in rec["truncated"]


def test_pr_page_query_fetches_newest_top_level_comments():
    assert "comments(last:50) { totalCount nodes { author { __typename login } body createdAt } }" in PR_PAGE_QUERY


def _first_comment(rec):
    return rec["review_threads"][0]["comments"][0]


def test_inline_comment_keeps_code_context_fields():
    c = _first_comment(build_record(NODE, "", redact))
    assert c["diff_hunk"] == "@@ -1,2 +1,3 @@\n+x = 1"
    assert c["line"] == 3
    assert c["original_line"] == 2
    assert c["created_at"] == "2026-01-01T12:00:00Z"
    assert c["outdated"] is False


def test_inline_comment_without_new_keys_still_builds():
    node = copy.deepcopy(NODE)
    node["reviewThreads"]["nodes"][0]["comments"]["nodes"] = [{"author": {"login": "bob"}, "body": "x", "path": "a.py"}]
    c = _first_comment(build_record(node, "", redact))
    assert c["diff_hunk"] is None
    assert c["line"] is None and c["original_line"] is None and c["created_at"] is None
    assert c["outdated"] is False


def test_diff_hunk_is_redacted():
    node = copy.deepcopy(NODE)
    node["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["diffHunk"] = "+key = AKIA" "IOSFODNN7EXAMPLE"
    rec = build_record(node, "", redact)
    assert "AKIA" "IOSFODNN7EXAMPLE" not in _first_comment(rec)["diff_hunk"]
    assert rec["redaction_count"] >= 1


def _hunk_of(text):
    node = copy.deepcopy(NODE)
    node["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["diffHunk"] = text
    return _first_comment(build_record(node, "", redact))["diff_hunk"]


def test_long_hunk_keeps_header_and_commented_last_line():
    text = "@@ -1,900 +1,900 @@ def f():\n" + "\n".join(f"+line{i} = {i}" for i in range(800)) + "\n+THE_COMMENTED_LINE"
    hunk = _hunk_of(text)
    assert hunk.startswith("@@ -1,900 +1,900 @@ def f():\n")
    assert hunk.endswith("+THE_COMMENTED_LINE")
    assert HUNK_TRUNCATION_MARKER in hunk
    assert len(hunk) <= HUNK_MAX_CHARS + len(HUNK_TRUNCATION_MARKER)


def test_short_hunk_is_unchanged():
    assert _hunk_of("@@ -1 +1 @@\n+x") == "@@ -1 +1 @@\n+x"


def test_long_hunk_without_header_keeps_tail():
    hunk = _hunk_of("+" + "a" * 5000 + "\n+LAST")
    assert hunk.endswith("+LAST")
    assert HUNK_TRUNCATION_MARKER in hunk
    assert len(hunk) <= HUNK_MAX_CHARS + len(HUNK_TRUNCATION_MARKER)


def test_query_requests_inline_comment_code_context():
    for field in ("diffHunk", "originalLine", "outdated"):
        assert field in PR_PAGE_QUERY


def test_build_record_flags_a_partial_diff():
    assert "diff" in build_record(NODE, PartialDiff("d"), redact)["truncated"]
    assert "diff" not in build_record(NODE, "d", redact)["truncated"]


def test_build_record_stores_whether_each_author_is_a_bot():
    node = copy.deepcopy(NODE)
    app = {"__typename": "Bot", "login": "example-reviewer-app"}
    node["author"] = app
    node["reviews"]["nodes"][0]["author"] = app
    node["comments"]["nodes"][0]["author"] = app
    node["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["author"] = None
    rec = build_record(node, "", redact)
    assert rec["author_is_bot"] is True
    assert rec["reviews"][0]["author_is_bot"] is True
    assert rec["conversation_comments"][0]["author_is_bot"] is True
    assert rec["review_threads"][0]["comments"][0]["author_is_bot"] is False


def test_listing_requests_every_author_type():
    assert PR_PAGE_QUERY.count("author { __typename login }") == 4
    assert PR_PAGE_QUERY.count("author {") == 4
