from __future__ import annotations

from core.contracts import PartialDiff

from .kb_doc import render_kb_document


HUNK_MAX_CHARS = 2000
HUNK_TRUNCATION_MARKER = "\n[...hunk truncated...]\n"


def _is_truncated(connection: dict) -> bool:
    # Missing totalCount (older fakes, or a query without it) is treated as complete.
    total = connection.get("totalCount")
    return total is not None and total > len(connection["nodes"])


def build_record(node: dict, diff: str, redact_fn, *, diff_unavailable: bool = False) -> dict:
    # Every string stored here goes through clean(), except the enum, timestamp, bool and
    # number fields (state, merged_at, check_state, review state, is_resolved, ids, counts, inline-comment
    # line, original_line, created_at, outdated).
    # Keep that list in step with NON_FREE_TEXT_LEAVES in tests/unit/test_records.py.
    redaction_count = 0

    def clean(text: str | None) -> str:
        nonlocal redaction_count
        redacted, count = redact_fn(text or "")
        redaction_count += count
        return redacted

    def clean_opt(text: str | None) -> str | None:
        return None if text is None else clean(text)

    def _login(obj: dict | None) -> str | None:
        return clean_opt(obj.get("login")) if obj else None

    def _is_bot_author(obj: dict | None) -> bool:
        return bool(obj) and obj.get("__typename") == "Bot"

    def clean_hunk(text: str | None) -> str | None:
        # Redact before capping so a secret cut by the cap cannot survive as an unredacted prefix.
        if text is None:
            return None
        cleaned = clean(text)
        if len(cleaned) <= HUNK_MAX_CHARS:
            return cleaned
        # GitHub's hunk ends at the commented line, so keep the @@ header and the tail, not the head.
        header = cleaned.split("\n", 1)[0] + "\n" if cleaned.startswith("@@") else ""
        header = header[:200]
        tail = cleaned[len(cleaned) - (HUNK_MAX_CHARS - len(header)) :]
        return header + HUNK_TRUNCATION_MARKER + tail

    diff_text = "" if diff_unavailable else clean(diff)

    review_threads = []
    comment_connections_truncated = False
    for t in node["reviewThreads"]["nodes"]:
        comment_connections_truncated |= _is_truncated(t["comments"])
        review_threads.append(
            {
                "is_resolved": t["isResolved"],
                "comments": [
                    {
                        "author": _login(c["author"]),
                        "author_is_bot": _is_bot_author(c["author"]),
                        "body": clean(c["body"]),
                        "path": clean_opt(c.get("path")),
                        # Absent on nodes and records from before these fields were collected.
                        "diff_hunk": clean_hunk(c.get("diffHunk")),
                        "line": c.get("line"),
                        "original_line": c.get("originalLine"),
                        "created_at": c.get("createdAt"),
                        "outdated": bool(c.get("outdated", False)),
                    }
                    for c in t["comments"]["nodes"]
                ],
            }
        )

    reviews = [
        {
            "author": _login(r["author"]),
            "author_is_bot": _is_bot_author(r["author"]),
            "state": r["state"],
            "body": clean(r["body"]),
        }
        for r in node["reviews"]["nodes"]
    ]

    # Records from before top-level comments were collected, and fakes, have no "comments" connection.
    comments_connection = node.get("comments") or {"nodes": []}
    conversation_comments = [
        {
            "author": _login(c.get("author")),
            "author_is_bot": _is_bot_author(c.get("author")),
            "body": clean(c.get("body")),
            "created_at": c.get("createdAt"),
        }
        for c in comments_connection["nodes"]
    ]

    status_nodes = node.get("latestStatus", {}).get("nodes", [])
    check_state = None
    if status_nodes:
        rollup = status_nodes[0]["commit"].get("statusCheckRollup")
        check_state = rollup["state"] if rollup else None

    review_requests = []
    for r in node["reviewRequests"]["nodes"]:
        rr = r["requestedReviewer"]
        if rr is None:
            continue
        val = rr.get("login") or rr.get("name")
        if val:
            review_requests.append(clean(val))

    linked_issues = [
        {"number": i["number"], "title": clean(i["title"])} for i in node["closingIssuesReferences"]["nodes"]
    ]

    truncated = [
        name
        for name, flagged in [
            ("diff", not diff_unavailable and isinstance(diff, PartialDiff)),
            ("files", _is_truncated(node["files"])),
            ("commits", _is_truncated(node["commits"])),
            ("review_threads", _is_truncated(node["reviewThreads"])),
            ("review_comments", comment_connections_truncated),
            ("reviews", _is_truncated(node["reviews"])),
            ("conversation_comments", _is_truncated(comments_connection)),
        ]
        if flagged
    ]

    title = clean(node["title"])
    body = clean(node.get("body"))
    commit_messages = [clean(c["commit"]["message"]) for c in node["commits"]["nodes"]]

    return {
        "number": node["number"],
        "title": title,
        "body": body,
        "author": _login(node.get("author")),
        "author_is_bot": _is_bot_author(node.get("author")),
        "state": node["state"],
        "merged_at": node.get("mergedAt"),
        "created_at": node.get("createdAt"),
        "updated_at": node.get("updatedAt"),
        "labels": [clean(lbl["name"]) for lbl in node["labels"]["nodes"]],
        "files": [
            {"path": clean(f["path"]), "additions": f["additions"], "deletions": f["deletions"]}
            for f in node["files"]["nodes"]
        ],
        "commit_messages": commit_messages,
        "review_threads": review_threads,
        "reviews": reviews,
        "conversation_comments": conversation_comments,
        "review_requests": review_requests,
        "linked_issues": linked_issues,
        "check_state": check_state,
        "diff": diff_text,
        "diff_unavailable": diff_unavailable,
        "truncated": truncated,
        "redaction_count": redaction_count,
    }


def estimate_embedding_tokens(org: str, repo: str, record: dict) -> int:
    # Bedrock embeds the rendered Markdown, not the JSON record.
    return len(render_kb_document(org, repo, record)) // 4
