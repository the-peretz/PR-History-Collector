"""Read-only PR history over authenticated streamable HTTP."""

import hmac
import os
from contextlib import contextmanager

from core.history import History
from core.registry import RegistryHistory, enabled
from providers.storage import StorageConfig, make_store
from knowledge_base import MAX_QUERY_CHARS, search_from_env
from providers.ai import generator_from_env
from rules_miner.rules_store import approved_rules

from .budget import MAX_SEARCH_HIT_CHARS, MAX_TOP_K, apply_budget, truncate_text
from .review import suggest
from .lake import shape_pr_record, summarize_pr


@contextmanager
def _provider():
    # Never expose store paths, credentials or upstream response bodies via MCP.
    try:
        yield
    except Exception:
        raise RuntimeError("History lookup failed") from None


def make_tool_impls(history: History, lookup=None):
    if lookup is None:
        lookup = search_from_env(history)

    generator = generator_from_env() if os.getenv("ENABLE_AI_REVIEW") == "true" else None

    def resolve(repo):
        if repo.isascii():
            matches = [r for r in history.repos if repo.lower() in (r, r.split("/")[1])]
            if len(matches) == 1:
                return history.require(matches[0])
        raise ValueError("Unknown or ambiguous repository. Use list_repos.")

    def list_repos() -> list[dict]:
        """List configured repositories. Use name (owner/name) for other tools."""
        items = []
        for full in sorted(history.repos):
            org, repo = full.split("/")
            items.append(dict(org=org, repo=repo, name=full))
        return apply_budget(items, "Ask the administrator for a narrower REPOS list.")

    def get_pr_record(
        repo: str, pr_number: int, include_diff: bool = False, diff_offset: int = 0, include_bot_reviews: bool = False
    ) -> dict:
        """Fetch a PR. Set include_diff and follow next_diff_offset until null. Bots are summarized by default."""
        repo = resolve(repo)
        if type(diff_offset) is not int or diff_offset < 0:
            return {"error": "invalid_diff_offset"}
        if type(pr_number) is not int or not 1 <= pr_number < 2**63:
            return {"error": "invalid_pr_number"}
        with _provider():
            record = history.record(repo, pr_number)
            if record is None:
                return {"error": "not_found", "repo": repo, "pr_number": pr_number}
            shaped = shape_pr_record(record, include_diff, diff_offset, include_bot_reviews)
            return apply_budget(shaped, "Use next_diff_offset or omit diff and bot reviews.")

    def get_repo_rules(repo: str) -> dict:
        """Get verified and approved review guidance for one repository."""
        repo = resolve(repo)
        with _provider():
            doc = approved_rules(history, repo)
            if not doc:
                return {"status": "not_approved"}
            result = {key: doc[key] for key in ("rules", "generated_at", "rules_hash")}
            if generator is not None:
                result["ai_review"] = True
            return apply_budget(dict(status="ok", **result), "Review the complete approved document before use.")

    def hits(repo, query, limit, *, rank=False):
        # Cutting raw input can leave a partial secret that the redactor cannot recognize.
        if len(query) > MAX_QUERY_CHARS:
            raise ValueError("Query too long")
        seen = set()
        rows = lookup(repo, query, limit)[:limit]
        if rank:
            rows = sorted(rows, key=lambda r: (-r["score"], r["pr_number"], r["text"]))
        for hit in rows:
            number = hit["pr_number"]
            if hit["repo"] != repo:
                raise ValueError("Invalid scope")
            if number not in seen:
                seen.add(number)
                yield hit

    def search_pr_history(query: str, repo: str | None = None, top_k: int = 5) -> list[dict]:
        """Search one repo or omit repo to search all allowed repos (maximum 20). Up to ten PRs total."""
        repos = [resolve(repo)] if repo is not None else sorted(history.repos)
        if len(repos) > 20:
            raise ValueError("Too many repositories. Specify repo.")
        limit = max(1, min(top_k, MAX_TOP_K))
        with _provider():
            rows = []
            for name in repos:
                rows.extend(hits(history.require(name), query, limit, rank=repo is None))
            if repo is None:
                if sorted(history.repos) != repos:
                    raise ValueError
                rows.sort(key=lambda r: (-r["score"], r["repo"], r["pr_number"]))
            results = [dict(hit, text=truncate_text(hit["text"], MAX_SEARCH_HIT_CHARS)) for hit in rows[:limit]]
            return apply_budget(results, "Narrow the query or reduce top_k.")

    def similar_records(repo, title, paths, count):
        query = f"{title}\nFiles changed: {', '.join(paths)}"
        scores = {hit["pr_number"]: hit["score"] for hit in hits(repo, query, 20)}
        for record in history.records_by_number(repo, scores):
            yield record, scores[record["number"]]
            count -= 1
            if not count:
                break

    def get_similar_prs(title: str, files_changed: list[str], repo: str) -> list[dict]:
        """Find up to five similar PRs. The combined title and file query must fit in 4,096 characters."""
        repo = resolve(repo)
        with _provider():
            results = [
                dict(summarize_pr(record), repo=repo, score=score)
                for record, score in similar_records(repo, title, files_changed, 5)
            ]
            return apply_budget(results, "Use a more specific title.")

    def review_changes(
        repo: str, rules_hash: str, files: list[dict[str, str]], commits: list[str] | None = None
    ) -> dict:
        """Review ten filename/patch pairs against verified guidance. Optional commit subjects enable review context."""
        repo = resolve(repo)
        with _provider():
            doc = approved_rules(history, repo)
            if not doc or doc["rules_hash"] != rules_hash:
                raise ValueError
            findings = suggest(generator, similar_records, repo, doc["rules"], files, commits)
            if approved_rules(history, repo) != doc:
                raise ValueError
            return {"findings": findings}

    tools = (list_repos, get_pr_record, get_repo_rules, search_pr_history, get_similar_prs)
    if generator is not None:
        tools += (review_changes,)
    return {tool.__name__: tool for tool in tools}


class BearerAuthMiddleware:
    def __init__(self, app, token: str):
        if not token or not token.isascii() or not token.isprintable() or " " in token:
            raise ValueError("Set MCP_BEARER_TOKEN to a non-empty ASCII token without whitespace")
        self.app = app
        self.expected = b"Bearer " + token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] == "http":
            auth = [v for k, v in scope["headers"] if k.lower() == b"authorization"]
            if len(auth) != 1 or not hmac.compare_digest(auth[0], self.expected):
                headers = [(b"www-authenticate", b"Bearer")]
                await send({"type": "http.response.start", "status": 401, "headers": headers})
                await send({"type": "http.response.body", "body": b"Unauthorized"})
                return
        elif scope["type"] != "lifespan":
            raise RuntimeError("Unsupported ASGI scope")
        await self.app(scope, receive, send)


def create_app(history: History, token: str, lookup=None):
    from fastmcp import FastMCP
    from starlette.responses import JSONResponse

    server = FastMCP("pr-history", strict_input_validation=True, mask_error_details=True)

    @server.custom_route("/health", methods=["GET"])
    async def health(request):
        return JSONResponse({"status": "ok"})

    for tool in make_tool_impls(history, lookup).values():
        server.tool(tool)
    app = server.http_app(path="/mcp", transport="streamable-http", json_response=True, stateless_http=True)
    return BearerAuthMiddleware(app, token)


def main():
    try:
        import uvicorn

        history = RegistryHistory(make_store(StorageConfig.from_env())) if enabled() else History.from_env()
        app = create_app(history, os.getenv("MCP_BEARER_TOKEN", ""))
    except ImportError:
        raise SystemExit("Install the mcp extra to run mcp-server") from None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    uvicorn.run(app, host=os.getenv("MCP_HOST", "127.0.0.1"), port=int(os.getenv("MCP_PORT", "8000")))
