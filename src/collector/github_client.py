from __future__ import annotations

import logging
import math
import random
import time
from typing import Callable, Iterator, NoReturn

import httpx

from core.contracts import PartialDiff

from .github_auth import TokenProvider
from .queries import PR_PAGE_QUERY

GITHUB_API = "https://api.github.com"
GRAPHQL_URL = f"{GITHUB_API}/graphql"
DIFF_ACCEPT = "application/vnd.github.v3.diff"

MAX_ATTEMPTS = 5
BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 30.0
RATE_LIMIT_BASE_S = 60.0
# A single wait above this is refused, not capped.
MAX_SLEEP_S = 3600.0
# Cumulative sleep allowed across the retries of one request, and across every request on one client.
MAX_TOTAL_SLEEP_S = 3600.0
MAX_RUN_SLEEP_S = 10800.0
RETRYABLE_STATUS = {500, 502, 503, 504}
DIFF_UNAVAILABLE_STATUS = {406, 422}

log = logging.getLogger(__name__)


class DiffUnavailable(Exception):
    """GitHub will not return this PR's diff (too large, or retries exhausted)."""

    def __init__(self, reason: str):
        super().__init__(f"diff unavailable: {reason}")
        self.reason = reason


class GitHubGraphQLError(RuntimeError):
    pass


def _parse_float(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except ValueError:
        return None
    return None if math.isnan(parsed) else parsed


def _parse_wait(value: str | None) -> float | None:
    """Seconds from a Retry-After value; None when missing, non-numeric, NaN or negative."""
    parsed = _parse_float(value)
    return parsed if parsed is not None and parsed >= 0 else None


def _only_reviewers_hidden(body: dict) -> bool:
    """True when data came back and every error is a requested reviewer the App may not read (e.g. a team)."""
    errors = body.get("errors")
    if body.get("data") is None or not isinstance(errors, list) or not errors:
        return False
    return all(
        isinstance(e, dict) and isinstance(e.get("path"), list) and e["path"][-1:] == ["requestedReviewer"]
        for e in errors
    )


def _graphql_rate_limited(resp: httpx.Response) -> bool:
    try:
        body = resp.json()
    except ValueError:
        return False
    errors = body.get("errors") if isinstance(body, dict) else None
    if not isinstance(errors, list) or not errors or _only_reviewers_hidden(body):
        return False
    if _parse_float(resp.headers.get("x-ratelimit-remaining")) == 0:
        return True
    return any(
        isinstance(e, dict) and (e.get("type") == "RATE_LIMITED" or "rate limit" in str(e.get("message", "")).lower())
        for e in errors
    )


class GitHubClient:
    def __init__(
        self,
        token_provider: TokenProvider,
        http: httpx.Client,
        *,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
        now: Callable[[], float] = time.time,
        max_total_sleep_s: float = MAX_TOTAL_SLEEP_S,
        max_run_sleep_s: float = MAX_RUN_SLEEP_S,
    ):
        self.tp = token_provider
        self.http = http
        self._sleep = sleep
        self._jitter = jitter
        self._now = now
        self._max_total_sleep_s = max_total_sleep_s
        self._max_run_sleep_s = max_run_sleep_s
        self._run_spent = 0.0
        # Reset epoch of a proactive pause that was refused; the next request waits for it or fails fast.
        self._exhausted_reset: float | None = None

    def _auth_headers(self, accept: str) -> dict:
        return {
            "Accept": accept,
            "Authorization": f"Bearer {self.tp.get_token()}",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _request(self, method: str, url: str, *, accept: str, json: dict | None = None) -> httpx.Response:
        """Send one API request, retrying rate limits, 5xx and transport errors up to MAX_ATTEMPTS.

        Every wait counts against the per-request and per-client sleep budgets. A wait that does not
        fit is refused without sleeping, and the same exception as retry exhaustion is raised.
        Returns the final response for anything not retried. A GraphQL rate-limited 200 is returned on
        exhaustion, so graphql() can raise GitHubGraphQLError.
        """
        spent = 0.0
        if self._exhausted_reset is not None:
            delay = self._until(self._exhausted_reset)
            if not self._may_wait(delay, spent, "pending", 1, url):
                self._refuse_pending(method, url, delay)
            spent = self._wait(delay, spent, "pending", 1, url)
            self._exhausted_reset = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                # Only GETs follow redirects (a renamed repository answers 301); httpx drops Authorization when
                # the target is another origin. The tag survives a redirect, so callers can tell this request
                # from the token request made by _auth_headers.
                resp = self.http.request(
                    method,
                    url,
                    headers=self._auth_headers(accept),
                    json=json,
                    follow_redirects=method == "GET",
                    extensions={"api_url": url},
                )
            except httpx.TransportError:
                if attempt == MAX_ATTEMPTS:
                    raise
                delay = self._backoff_delay(attempt)
                if not self._may_wait(delay, spent, "transport", attempt, url):
                    raise
                spent = self._wait(delay, spent, "transport", attempt, url)
                continue
            delay = self._retry_delay(url, resp, attempt)
            if delay is None:
                if resp.is_success:
                    spent = self._proactive_pause(url, resp, attempt, spent)
                return resp
            if attempt == MAX_ATTEMPTS:
                resp.raise_for_status()
                return resp
            if not self._may_wait(delay, spent, resp.status_code, attempt, url):
                self._refuse(resp, url, delay)
            spent = self._wait(delay, spent, resp.status_code, attempt, url)
        raise AssertionError("unreachable: the loop always returns or raises")

    def _retry_delay(self, url: str, resp: httpx.Response, attempt: int) -> float | None:
        graphql_limited = url == GRAPHQL_URL and resp.status_code == 200 and _graphql_rate_limited(resp)
        if resp.status_code in (403, 429) or graphql_limited:
            retry_after = _parse_wait(resp.headers.get("retry-after"))
            if retry_after is not None:
                return retry_after
            remaining = _parse_float(resp.headers.get("x-ratelimit-remaining"))
            reset = _parse_float(resp.headers.get("x-ratelimit-reset"))
            if remaining == 0 and reset is not None:
                return self._until(reset)
            if resp.status_code == 429 or graphql_limited or "rate limit" in resp.text.lower():
                return RATE_LIMIT_BASE_S * 2 ** (attempt - 1)
        if resp.status_code in RETRYABLE_STATUS:
            return self._backoff_delay(attempt)
        return None

    def _proactive_pause(self, url: str, resp: httpx.Response, attempt: int, spent: float) -> float:
        remaining = _parse_float(resp.headers.get("x-ratelimit-remaining"))
        reset = _parse_float(resp.headers.get("x-ratelimit-reset"))
        if remaining is None or reset is None or remaining > 1:
            self._exhausted_reset = None
            return spent
        delay = self._until(reset)
        # The data is valid, so a refused pause returns it and the next request decides (see _request).
        if not self._may_wait(delay, spent, resp.status_code, attempt, url):
            self._exhausted_reset = reset
            return spent
        spent = self._wait(delay, spent, resp.status_code, attempt, url)
        self._exhausted_reset = None
        return spent

    def _backoff_delay(self, attempt: int) -> float:
        return min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** (attempt - 1)) + self._jitter()

    def _until(self, reset_epoch: float) -> float:
        return max(0.0, reset_epoch - self._now()) + 1

    def _may_wait(self, delay: float, spent: float, status: int | str, attempt: int, url: str) -> bool:
        room = min(
            MAX_SLEEP_S,
            self._max_total_sleep_s - spent,
            self._max_run_sleep_s - self._run_spent,
        )
        if delay <= room:
            return True
        log.warning(
            "github_retry_refused status=%s attempt=%d/%d wait_s=%.1f room_s=%.1f url=%s",
            status,
            attempt,
            MAX_ATTEMPTS,
            delay,
            room,
            url,
        )
        return False

    def _refuse(self, resp: httpx.Response, url: str, delay: float) -> NoReturn:
        # Same exception type that retry exhaustion raises for this response.
        if url == GRAPHQL_URL and resp.status_code == 200:
            raise GitHubGraphQLError(f"GitHub GraphQL refused a {delay:.1f}s wait over the sleep budget")
        raise httpx.HTTPStatusError(
            f"{resp.status_code} from {url}; refused a {delay:.1f}s wait over the sleep budget",
            request=resp.request,
            response=resp,
        )

    def _refuse_pending(self, method: str, url: str, delay: float) -> NoReturn:
        # A remembered exhaustion is refused before any response exists, so the exception is built here.
        if url == GRAPHQL_URL:
            raise GitHubGraphQLError(f"GitHub GraphQL refused a {delay:.1f}s wait over the sleep budget")
        request = httpx.Request(method, url, extensions={"api_url": url})
        raise httpx.HTTPStatusError(
            f"{url} refused a {delay:.1f}s wait over the sleep budget",
            request=request,
            response=httpx.Response(429, request=request),
        )

    def _wait(self, delay: float, spent: float, status: int | str, attempt: int, url: str) -> float:
        log.warning(
            "github_retry status=%s attempt=%d/%d sleep_s=%.1f url=%s",
            status,
            attempt,
            MAX_ATTEMPTS,
            delay,
            url,
        )
        self._sleep(delay)
        self._run_spent += delay
        return spent + delay

    def graphql(self, query: str, variables: dict) -> dict:
        resp = self._request(
            "POST",
            GRAPHQL_URL,
            accept="application/vnd.github+json",
            json={"query": query, "variables": variables},
        )
        resp.raise_for_status()
        body = resp.json()
        if _only_reviewers_hidden(body):
            # Count only: messages are free text from the API.
            log.warning("graphql_reviewers_hidden count=%d", len(body["errors"]))
        elif "errors" in body:
            raise GitHubGraphQLError(f"GraphQL errors: {body['errors']}")
        return body["data"]

    def get_diff(self, owner: str, repo: str, number: int) -> str:
        url = f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{number}"
        try:
            resp = self._request("GET", url, accept=DIFF_ACCEPT)
        except httpx.TransportError as exc:
            # Only the diff request is classified; a failing token fetch on the same client propagates unchanged.
            if exc.request.extensions.get("api_url") != url:
                raise
            raise DiffUnavailable(type(exc).__name__) from exc
        except httpx.HTTPStatusError as exc:
            if exc.request.extensions.get("api_url") != url or exc.response.status_code not in RETRYABLE_STATUS:
                raise
            raise DiffUnavailable(str(exc.response.status_code)) from exc
        if resp.status_code in DIFF_UNAVAILABLE_STATUS:
            raise DiffUnavailable(str(resp.status_code))
        resp.raise_for_status()
        return resp.text

    def _fetch_files_page(self, path: str, page: int) -> list[dict]:
        url = f"{GITHUB_API}{path}?per_page=100&page={page}"
        try:
            resp = self._request("GET", url, accept="application/vnd.github+json")
        except httpx.HTTPStatusError as exc:
            # Permanent refusals mean this PR has no usable file patches. Rate limits, 5xx and transport
            # errors propagate so the PR is skipped and retried on the next run.
            if exc.request.extensions.get("api_url") == url and self._is_permanent_refusal(url, exc.response):
                raise DiffUnavailable(str(exc.response.status_code)) from exc
            raise
        if resp.status_code in DIFF_UNAVAILABLE_STATUS or self._is_permanent_refusal(url, resp):
            raise DiffUnavailable(str(resp.status_code))
        resp.raise_for_status()
        return resp.json()

    def _is_permanent_refusal(self, url: str, resp: httpx.Response) -> bool:
        if resp.status_code == 404:
            return True
        # A 403 that the retry logic recognises as a rate limit is transient.
        return resp.status_code == 403 and self._retry_delay(url, resp, 1) is None

    def get_pull_files_patch(self, owner: str, repo: str, number: int, max_pages: int = 10) -> str:
        """Per-file patches from GET /pulls/{n}/files as diff blocks, for PRs whose full diff is refused.

        Return a PartialDiff if any file has a missing or empty patch, a later page is permanently
        refused, or the page limit is reached with a full page. Raise DiffUnavailable if no patches
        are available. Transient failures on any page propagate so the PR is retried.
        """
        path = f"/repos/{owner}/{repo}/pulls/{number}/files"
        blocks: list[str] = []
        partial = False
        for page in range(1, max_pages + 1):
            try:
                files = self._fetch_files_page(path, page)
            except DiffUnavailable as exc:
                if page == 1:
                    raise
                log.warning(
                    "files_patch_partial repo=%s/%s pr=%d pages_read=%d error=%s",
                    owner,
                    repo,
                    number,
                    page - 1,
                    type(exc).__name__,
                )
                partial = True
                break
            for f in files:
                patch = f.get("patch")
                if not patch:
                    partial = True
                    continue
                new = f["filename"]
                old = f.get("previous_filename") or new
                blocks.append(f"diff --git a/{old} b/{new}\n{patch}\n")
            if len(files) < 100:
                break
        else:
            # A full last page: assume more files follow rather than call the diff complete.
            partial = True
            log.warning("files_patch_truncated repo=%s/%s pr=%d max_pages=%d", owner, repo, number, max_pages)
        if not blocks:
            raise DiffUnavailable("no file patches")
        text = "".join(blocks)
        return PartialDiff(text) if partial else text

    def iter_pr_pages(self, owner: str, repo: str, cursor: str | None) -> Iterator[dict]:
        configured = f"{owner}/{repo}"
        renamed = False
        while True:
            data = self.graphql(PR_PAGE_QUERY, {"owner": owner, "name": repo, "cursor": cursor})
            current = data["repository"].get("nameWithOwner")
            if not renamed and current and current.lower() != configured.lower():
                renamed = True
                # Records stay under the configured name, so only the operator can switch it.
                log.warning("repo_renamed configured=%s current=%s", configured, current)
            prs = data["repository"]["pullRequests"]
            yield prs
            if not prs["pageInfo"]["hasNextPage"]:
                return
            cursor = prs["pageInfo"]["endCursor"]
