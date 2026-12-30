from collector.bots import is_bot
from .budget import MAX_TOOL_DIFF_CHARS, truncate_text


def _summary(items: list[dict], with_states: bool) -> dict:
    authors: dict[str, int] = {}
    states: dict[str, int] = {}
    for item in items:
        authors[item["author"]] = authors.get(item["author"], 0) + 1
        if with_states:
            states[item.get("state")] = states.get(item.get("state"), 0) + 1
    out = {"count": len(items), "authors": authors}
    if with_states:
        out["states"] = states
    return out


def _cap_comment(c: dict) -> dict:
    return dict(c, body=truncate_text(c.get("body")))


def shape_pr_record(record: dict, include_diff: bool, diff_offset: int = 0, include_bot_reviews: bool = False) -> dict:
    out = dict(record)
    diff = record.get("diff") or ""
    if include_diff:
        page = diff[diff_offset : diff_offset + MAX_TOOL_DIFF_CHARS]
        end = diff_offset + len(page)
        out["diff"] = page
        out["diff_offset"] = diff_offset
        out["diff_chars"] = len(diff)
        out["diff_truncated"] = end < len(diff)
        out["next_diff_offset"] = end if end < len(diff) else None
    else:
        out.pop("diff", None)
        out["diff_omitted"] = True
        out["diff_chars"] = len(diff)

    if "body" in out:
        out["body"] = truncate_text(out["body"])
    if "commit_messages" in out:
        out["commit_messages"] = [truncate_text(m) for m in out["commit_messages"]]

    reviews = record.get("reviews", [])
    bot_comments: list[dict] = []
    if "reviews" in out:
        if include_bot_reviews:
            kept = reviews
        else:
            kept = [r for r in reviews if not is_bot(r.get("author"), r.get("author_is_bot"))]
            bots = [r for r in reviews if is_bot(r.get("author"), r.get("author_is_bot"))]
            if bots:
                out["bot_reviews"] = _summary(bots, with_states=True)
        out["reviews"] = [_cap_comment(r) for r in kept]

    if "conversation_comments" in out:
        comments = record["conversation_comments"]
        if include_bot_reviews:
            kept = comments
        else:
            kept = [c for c in comments if not is_bot(c.get("author"), c.get("author_is_bot"))]
            bot_comments += [c for c in comments if is_bot(c.get("author"), c.get("author_is_bot"))]
        out["conversation_comments"] = [_cap_comment(c) for c in kept]

    if "review_threads" in out:
        threads = []
        for t in record["review_threads"]:
            t_comments = t.get("comments", [])
            if include_bot_reviews:
                kept = t_comments
            else:
                kept = [c for c in t_comments if not is_bot(c.get("author"), c.get("author_is_bot"))]
                bot_comments += [c for c in t_comments if is_bot(c.get("author"), c.get("author_is_bot"))]
            threads.append(dict(t, comments=[_cap_comment(c) for c in kept]))
        out["review_threads"] = threads

    if bot_comments:
        out["bot_comments"] = _summary(bot_comments, with_states=False)
    return out


def summarize_pr(record: dict) -> dict:
    return {
        "number": record["number"],
        "title": record.get("title", ""),
        "merged_at": record.get("merged_at"),
        "review_states": [r.get("state") for r in record.get("reviews", [])],
        "unresolved_threads": sum(1 for t in record.get("review_threads", []) if not t.get("is_resolved")),
        "labels": record.get("labels", []),
    }
