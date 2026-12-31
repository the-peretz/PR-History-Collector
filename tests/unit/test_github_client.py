import logging

import httpx
import pytest
import respx

from collector.github_auth import TokenProvider
from collector.github_client import DiffUnavailable, GitHubClient, GitHubGraphQLError
from collector.queries import PR_PAGE_QUERY
from core.contracts import PartialDiff

TEST_PRIVATE_KEY: str
TOKEN_URL = "https://api.github.com/app/installations/987654/access_tokens"
GRAPHQL_URL = "https://api.github.com/graphql"
DIFF_URL = "https://api.github.com/repos/example/widgets/pulls/7"
RATE_LIMITED_BODY = {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]}


@pytest.fixture(autouse=True)
def _set_test_private_key(monkeypatch, test_private_key):
    monkeypatch.setitem(globals(), "TEST_PRIVATE_KEY", test_private_key)


def _client(**kwargs):
    http = httpx.Client()
    tp = TokenProvider("123456", 987654, globals()["TEST_PRIVATE_KEY"], http)
    sleeps: list[float] = []
    options = {"sleep": sleeps.append, "jitter": lambda: 0.5, "now": lambda: 1000.0, **kwargs}
    gh = GitHubClient(tp, http, **options)
    return gh, http, sleeps


def _mock_token():
    respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(201, json={"token": "v1.tok", "expires_at": "2999-01-01T00:00:00Z"})
    )


@respx.mock
def test_graphql_sets_auth_and_returns_data():
    respx.post("https://api.github.com/app/installations/987654/access_tokens").mock(
        return_value=httpx.Response(201, json={"token": "v1.tok", "expires_at": "2999-01-01T00:00:00Z"})
    )
    route = respx.post("https://api.github.com/graphql").mock(
        return_value=httpx.Response(200, json={"data": {"ok": True}})
    )
    gh, http, _sleeps = _client()
    data = gh.graphql("query{}", {})
    http.close()
    assert data == {"ok": True}
    assert route.calls.last.request.headers["authorization"] == "Bearer v1.tok"


@respx.mock
def test_get_diff_requests_diff_media_type():
    respx.post("https://api.github.com/app/installations/987654/access_tokens").mock(
        return_value=httpx.Response(201, json={"token": "v1.tok", "expires_at": "2999-01-01T00:00:00Z"})
    )
    route = respx.get("https://api.github.com/repos/example/widgets/pulls/7").mock(
        return_value=httpx.Response(200, text="diff --git a b")
    )
    gh, http, _sleeps = _client()
    diff = gh.get_diff("example", "widgets", 7)
    http.close()
    assert diff == "diff --git a b"
    assert "diff" in route.calls.last.request.headers["accept"]


@respx.mock
def test_iter_pr_pages_follows_cursor():
    respx.post("https://api.github.com/app/installations/987654/access_tokens").mock(
        return_value=httpx.Response(201, json={"token": "v1.tok", "expires_at": "2999-01-01T00:00:00Z"})
    )
    page1 = {
        "data": {
            "repository": {
                "pullRequests": {"pageInfo": {"hasNextPage": True, "endCursor": "C1"}, "nodes": [{"number": 1}]}
            }
        }
    }
    page2 = {
        "data": {
            "repository": {
                "pullRequests": {"pageInfo": {"hasNextPage": False, "endCursor": "C2"}, "nodes": [{"number": 2}]}
            }
        }
    }
    respx.post("https://api.github.com/graphql").mock(
        side_effect=[httpx.Response(200, json=page1), httpx.Response(200, json=page2)]
    )
    gh, http, _sleeps = _client()
    pages = list(gh.iter_pr_pages("example", "widgets", None))
    http.close()
    assert [p["nodes"][0]["number"] for p in pages] == [1, 2]


@respx.mock
def test_429_retry_after_then_success():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": "2"}, json={}),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    gh, http, sleeps = _client()
    data = gh.graphql("query{}", {})
    http.close()
    assert data == {"ok": True}
    assert route.call_count == 2
    assert sleeps == [2.0]


@respx.mock
def test_retry_after_over_budget_fails_fast_without_sleeping():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(return_value=httpx.Response(429, headers={"retry-after": "86400"}, json={}))
    gh, http, sleeps = _client()
    with pytest.raises(httpx.HTTPStatusError, match="86400"):
        gh.graphql("query{}", {})
    http.close()
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_graphql_rate_limited_wait_over_budget_fails_fast():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(
        return_value=httpx.Response(
            200,
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "88000"},
            json=RATE_LIMITED_BODY,
        )
    )
    gh, http, sleeps = _client()
    with pytest.raises(GitHubGraphQLError, match="87001"):
        gh.graphql("query{}", {})
    http.close()
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_cumulative_wait_budget_per_request_refuses_the_overflowing_wait():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": "1500"}, json={}),
            httpx.Response(429, headers={"retry-after": "1500"}, json={}),
            httpx.Response(429, headers={"retry-after": "1500"}, json={}),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    gh, http, sleeps = _client()
    with pytest.raises(httpx.HTTPStatusError):
        gh.graphql("query{}", {})
    http.close()
    assert route.call_count == 3
    assert sleeps == [1500.0, 1500.0]


@respx.mock
def test_run_wait_budget_spans_requests_on_one_client():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": "1500"}, json={}),
            httpx.Response(200, json={"data": {"ok": True}}),
            httpx.Response(429, headers={"retry-after": "1500"}, json={}),
        ]
    )
    gh, http, sleeps = _client(max_run_sleep_s=2000.0)
    assert gh.graphql("query{}", {}) == {"ok": True}
    with pytest.raises(httpx.HTTPStatusError):
        gh.graphql("query{}", {})
    http.close()
    assert route.call_count == 3
    assert sleeps == [1500.0]


@respx.mock
def test_transport_retry_refused_when_backoff_exceeds_request_budget():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(side_effect=[httpx.ConnectError("x"), httpx.Response(200, json={})])
    gh, http, sleeps = _client(max_total_sleep_s=1.0)
    with pytest.raises(httpx.ConnectError):
        gh.graphql("query{}", {})
    http.close()
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_refused_post_success_pause_returns_valid_data():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(
        return_value=httpx.Response(
            200,
            headers={"x-ratelimit-remaining": "1", "x-ratelimit-reset": "88000"},
            json={"data": {"ok": True}},
        )
    )
    gh, http, sleeps = _client()
    assert gh.graphql("query{}", {}) == {"ok": True}
    http.close()
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_request_after_refused_pause_fails_fast_without_sending():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(
        return_value=httpx.Response(
            200,
            headers={"x-ratelimit-remaining": "1", "x-ratelimit-reset": "88000"},
            json={"data": {"ok": True}},
        )
    )
    gh, http, sleeps = _client()
    assert gh.graphql("query{}", {}) == {"ok": True}
    with pytest.raises(GitHubGraphQLError, match="87001"):
        gh.graphql("query{}", {})
    http.close()
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_remembered_exhaustion_sleeps_once_the_wait_fits_the_budget():
    _mock_token()
    clock = {"now": 1000.0}
    route = respx.post(GRAPHQL_URL).mock(
        side_effect=[
            httpx.Response(
                200,
                headers={"x-ratelimit-remaining": "1", "x-ratelimit-reset": "1200"},
                json={"data": {"ok": True}},
            ),
            httpx.Response(
                200,
                headers={"x-ratelimit-remaining": "5", "x-ratelimit-reset": "1200"},
                json={"data": {"ok": True}},
            ),
        ]
    )
    gh, http, sleeps = _client(max_total_sleep_s=100.0, now=lambda: clock["now"])
    assert gh.graphql("query{}", {}) == {"ok": True}
    assert sleeps == []
    clock["now"] = 1150.0
    assert gh.graphql("query{}", {}) == {"ok": True}
    http.close()
    assert route.call_count == 2
    assert sleeps == [51.0]


@respx.mock
def test_within_budget_pause_sleeps_and_next_request_is_not_delayed():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(
        side_effect=[
            httpx.Response(
                200,
                headers={"x-ratelimit-remaining": "1", "x-ratelimit-reset": "1100"},
                json={"data": {"ok": True}},
            ),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    gh, http, sleeps = _client()
    assert gh.graphql("query{}", {}) == {"ok": True}
    assert gh.graphql("query{}", {}) == {"ok": True}
    http.close()
    assert route.call_count == 2
    assert sleeps == [101.0]


@pytest.mark.parametrize("retry_after", ["-1", "nan", "Wed, 21 Oct 2026 07:28:00 GMT", "abc", ""])
@respx.mock
def test_invalid_retry_after_falls_back_to_rate_limit_backoff(retry_after):
    _mock_token()
    respx.post(GRAPHQL_URL).mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": retry_after}, json={}),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    gh, http, sleeps = _client()
    assert gh.graphql("query{}", {}) == {"ok": True}
    http.close()
    assert sleeps == [60.0]


@respx.mock
def test_infinite_retry_after_fails_fast():
    _mock_token()
    respx.post(GRAPHQL_URL).mock(return_value=httpx.Response(429, headers={"retry-after": "inf"}, json={}))
    gh, http, sleeps = _client()
    with pytest.raises(httpx.HTTPStatusError):
        gh.graphql("query{}", {})
    http.close()
    assert sleeps == []


@pytest.mark.parametrize("reset", ["soon", "nan"])
@respx.mock
def test_invalid_reset_falls_back_to_rate_limit_backoff(reset):
    _mock_token()
    respx.post(GRAPHQL_URL).mock(
        side_effect=[
            httpx.Response(429, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset}, json={}),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    gh, http, sleeps = _client()
    assert gh.graphql("query{}", {}) == {"ok": True}
    http.close()
    assert sleeps == [60.0]


@respx.mock
def test_non_numeric_remaining_skips_proactive_pause():
    _mock_token()
    respx.post(GRAPHQL_URL).mock(
        return_value=httpx.Response(
            200,
            headers={"x-ratelimit-remaining": "lots", "x-ratelimit-reset": "1100"},
            json={"data": {"ok": True}},
        )
    )
    gh, http, sleeps = _client()
    assert gh.graphql("query{}", {}) == {"ok": True}
    http.close()
    assert sleeps == []


@respx.mock
def test_5xx_backoff_with_jitter_then_success():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(
        side_effect=[
            httpx.Response(502, json={}),
            httpx.Response(502, json={}),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    gh, http, sleeps = _client()
    data = gh.graphql("query{}", {})
    http.close()
    assert data == {"ok": True}
    assert route.call_count == 3
    assert sleeps == [1.5, 2.5]


@respx.mock
def test_transport_error_is_retried():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(
        side_effect=[httpx.ConnectError("x"), httpx.Response(200, json={"data": {"ok": True}})]
    )
    gh, http, sleeps = _client()
    data = gh.graphql("query{}", {})
    http.close()
    assert data == {"ok": True}
    assert route.call_count == 2
    assert sleeps == [1.5]


@respx.mock
def test_5xx_exhausts_attempts_and_raises():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(return_value=httpx.Response(503, json={}))
    gh, http, sleeps = _client()
    with pytest.raises(httpx.HTTPStatusError):
        gh.graphql("query{}", {})
    http.close()
    assert route.call_count == 5
    assert sleeps == [1.5, 2.5, 4.5, 8.5]


@respx.mock
def test_403_permission_error_not_retried():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(
        return_value=httpx.Response(403, json={"message": "Resource not accessible by integration"})
    )
    gh, http, sleeps = _client()
    with pytest.raises(httpx.HTTPStatusError):
        gh.graphql("query{}", {})
    http.close()
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_403_primary_limit_sleeps_until_reset():
    _mock_token()
    respx.post(GRAPHQL_URL).mock(
        side_effect=[
            httpx.Response(
                403,
                headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1100"},
                json={"message": "API rate limit exceeded"},
            ),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    gh, http, sleeps = _client()
    data = gh.graphql("query{}", {})
    http.close()
    assert data == {"ok": True}
    assert sleeps == [101.0]


@respx.mock
def test_403_secondary_limit_without_headers_waits_a_minute():
    _mock_token()
    respx.post(GRAPHQL_URL).mock(
        side_effect=[
            httpx.Response(403, json={"message": "You have exceeded a secondary rate limit"}),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    gh, http, sleeps = _client()
    data = gh.graphql("query{}", {})
    http.close()
    assert data == {"ok": True}
    assert sleeps == [60.0]


@respx.mock
def test_graphql_200_rate_limited_body_is_retried_after_reset():
    _mock_token()
    respx.post(GRAPHQL_URL).mock(
        side_effect=[
            httpx.Response(
                200,
                headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1100"},
                json=RATE_LIMITED_BODY,
            ),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    gh, http, sleeps = _client()
    data = gh.graphql("query{}", {})
    http.close()
    assert data == {"ok": True}
    assert sleeps == [101.0]


@respx.mock
def test_graphql_rate_limited_200_exhausted_raises_graphql_error():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(
        return_value=httpx.Response(
            200,
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1100"},
            json=RATE_LIMITED_BODY,
        )
    )
    gh, http, sleeps = _client()
    with pytest.raises(GitHubGraphQLError):
        gh.graphql("query{}", {})
    http.close()
    assert route.call_count == 5
    assert sleeps == [101.0] * 4


@respx.mock
def test_successful_response_with_exhausted_quota_pauses_until_reset():
    _mock_token()
    respx.post(GRAPHQL_URL).mock(
        return_value=httpx.Response(
            200,
            headers={"x-ratelimit-remaining": "1", "x-ratelimit-reset": "1100"},
            json={"data": {"ok": True}},
        )
    )
    gh, http, sleeps = _client()
    data = gh.graphql("query{}", {})
    http.close()
    assert data == {"ok": True}
    assert sleeps == [101.0]


@respx.mock
def test_graphql_non_rate_limit_errors_raise_immediately():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(return_value=httpx.Response(200, json={"errors": [{"type": "NOT_FOUND"}]}))
    gh, http, sleeps = _client()
    with pytest.raises(GitHubGraphQLError):
        gh.graphql("query{}", {})
    http.close()
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_get_diff_406_is_diff_unavailable_without_retry():
    _mock_token()
    route = respx.get(DIFF_URL).mock(return_value=httpx.Response(406, text="too large"))
    gh, http, sleeps = _client()
    with pytest.raises(DiffUnavailable) as exc:
        gh.get_diff("example", "widgets", 7)
    http.close()
    assert exc.value.reason == "406"
    assert route.call_count == 1
    assert sleeps == []


@respx.mock
def test_get_diff_422_is_diff_unavailable_without_retry():
    _mock_token()
    route = respx.get(DIFF_URL).mock(return_value=httpx.Response(422, text="unprocessable"))
    gh, http, _sleeps = _client()
    with pytest.raises(DiffUnavailable) as exc:
        gh.get_diff("example", "widgets", 7)
    http.close()
    assert exc.value.reason == "422"
    assert route.call_count == 1


@respx.mock
def test_get_diff_5xx_exhausted_is_diff_unavailable():
    _mock_token()
    route = respx.get(DIFF_URL).mock(return_value=httpx.Response(502, text="bad gateway"))
    gh, http, _sleeps = _client()
    with pytest.raises(DiffUnavailable) as exc:
        gh.get_diff("example", "widgets", 7)
    http.close()
    assert exc.value.reason == "502"
    assert route.call_count == 5


@respx.mock
def test_get_diff_timeout_exhausted_is_diff_unavailable():
    _mock_token()
    route = respx.get(DIFF_URL).mock(side_effect=[httpx.ReadTimeout("t")] * 5)
    gh, http, sleeps = _client()
    with pytest.raises(DiffUnavailable) as exc:
        gh.get_diff("example", "widgets", 7)
    http.close()
    assert exc.value.reason == "ReadTimeout"
    assert route.call_count == 5
    assert len(sleeps) == 4


@respx.mock
def test_get_diff_404_is_http_error_not_diff_unavailable():
    _mock_token()
    respx.get(DIFF_URL).mock(return_value=httpx.Response(404, text="not found"))
    gh, http, _sleeps = _client()
    with pytest.raises(httpx.HTTPStatusError):
        gh.get_diff("example", "widgets", 7)
    http.close()


@respx.mock
def test_get_diff_token_failure_is_not_diff_unavailable():
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(503, json={}))
    gh, http, _sleeps = _client()
    with pytest.raises(httpx.HTTPStatusError):
        gh.get_diff("example", "widgets", 7)
    http.close()


@respx.mock
def test_get_diff_rate_limit_exhausted_is_http_error_not_diff_unavailable():
    _mock_token()
    route = respx.get(DIFF_URL).mock(return_value=httpx.Response(429, headers={"retry-after": "1"}, text="slow"))
    gh, http, sleeps = _client()
    with pytest.raises(httpx.HTTPStatusError):
        gh.get_diff("example", "widgets", 7)
    http.close()
    assert route.call_count == 5
    assert sleeps == [1.0] * 4


@respx.mock
def test_retry_sleeps_are_logged(caplog):
    _mock_token()
    respx.post(GRAPHQL_URL).mock(
        side_effect=[httpx.Response(502, json={}), httpx.Response(200, json={"data": {"ok": True}})]
    )
    gh, http, _sleeps = _client()
    caplog.set_level(logging.WARNING, logger="collector.github_client")
    gh.graphql("query{}", {})
    http.close()
    records = [r for r in caplog.records if r.name == "collector.github_client" and r.levelno == logging.WARNING]
    assert len(records) == 1
    assert "github_retry" in records[0].getMessage()
    assert "attempt=1/5" in records[0].getMessage()


FILES_URL = "https://api.github.com/repos/example/widgets/pulls/7/files"


def _files_page(n, start=0, patch=True):
    return [
        {"filename": f"f{start + i}.py", **({"patch": f"@@ -1 +1 @@\n+p{start + i}"} if patch else {})}
        for i in range(n)
    ]


@pytest.mark.parametrize("patch_fields", [{}, {"patch": ""}], ids=["missing", "empty"])
@respx.mock
def test_get_pull_files_patch_marks_diff_partial_when_skipping_patchless_files(patch_fields):
    _mock_token()
    files = [
        {"filename": "a.py", "patch": "@@ -1 +1 @@\n+a"},
        {"filename": "img.png", **patch_fields},
        {"filename": "new.py", "previous_filename": "old.py", "patch": "@@ -1 +1 @@\n+n"},
    ]
    route = respx.get(FILES_URL).mock(return_value=httpx.Response(200, json=files))
    gh, http, _ = _client()
    text = gh.get_pull_files_patch("example", "widgets", 7)
    http.close()
    assert isinstance(text, PartialDiff)
    assert "diff --git a/a.py b/a.py\n@@ -1 +1 @@\n+a" in text
    assert "img.png" not in text
    assert "diff --git a/old.py b/new.py\n@@ -1 +1 @@\n+n" in text
    assert route.call_count == 1
    assert "json" in route.calls.last.request.headers["accept"]


@respx.mock
def test_get_pull_files_patch_paginates_and_stops_at_max_pages():
    _mock_token()
    route = respx.get(FILES_URL).mock(return_value=httpx.Response(200, json=_files_page(100)))
    gh, http, _ = _client()
    text = gh.get_pull_files_patch("example", "widgets", 7, max_pages=3)
    http.close()
    assert route.call_count == 3
    assert [c.request.url.params["page"] for c in route.calls] == ["1", "2", "3"]
    assert all(c.request.url.params["per_page"] == "100" for c in route.calls)
    assert text.count("diff --git") == 300


@respx.mock
def test_get_pull_files_patch_stops_on_short_page():
    _mock_token()
    route = respx.get(FILES_URL).mock(
        side_effect=[httpx.Response(200, json=_files_page(100)), httpx.Response(200, json=_files_page(5, 100))]
    )
    gh, http, _ = _client()
    text = gh.get_pull_files_patch("example", "widgets", 7)
    http.close()
    assert route.call_count == 2
    assert text.count("diff --git") == 105


@respx.mock
def test_get_pull_files_patch_without_any_patch_is_diff_unavailable():
    _mock_token()
    respx.get(FILES_URL).mock(return_value=httpx.Response(200, json=_files_page(3, patch=False)))
    gh, http, _ = _client()
    with pytest.raises(DiffUnavailable):
        gh.get_pull_files_patch("example", "widgets", 7)
    http.close()


@respx.mock
def test_get_pull_files_patch_422_is_diff_unavailable():
    _mock_token()
    respx.get(FILES_URL).mock(return_value=httpx.Response(422, text="no"))
    gh, http, _ = _client()
    with pytest.raises(DiffUnavailable):
        gh.get_pull_files_patch("example", "widgets", 7)
    http.close()


@respx.mock
def test_get_pull_files_patch_404_and_plain_403_are_diff_unavailable():
    _mock_token()
    for status in (404, 403):
        respx.get(FILES_URL).mock(return_value=httpx.Response(status, text="nope"))
        gh, http, _ = _client()
        with pytest.raises(DiffUnavailable):
            gh.get_pull_files_patch("example", "widgets", 7)
        http.close()


@respx.mock
def test_get_pull_files_patch_rate_limit_and_5xx_stay_transient():
    _mock_token()
    for resp in (
        httpx.Response(429, text="slow down", headers={"retry-after": "0"}),
        httpx.Response(503, text="down"),
    ):
        respx.get(FILES_URL).mock(return_value=resp)
        gh, http, _ = _client()
        with pytest.raises(httpx.HTTPStatusError):
            gh.get_pull_files_patch("example", "widgets", 7)
        http.close()


@respx.mock
def test_get_pull_files_patch_warns_when_max_pages_truncates(caplog):
    _mock_token()
    respx.get(FILES_URL).mock(return_value=httpx.Response(200, json=_files_page(100)))
    gh, http, _ = _client()
    with caplog.at_level(logging.WARNING):
        gh.get_pull_files_patch("example", "widgets", 7, max_pages=2)
    http.close()
    assert "files_patch_truncated" in caplog.text


@respx.mock
def test_get_pull_files_patch_keeps_earlier_pages_after_a_later_permanent_refusal(caplog):
    _mock_token()
    respx.get(FILES_URL).mock(
        side_effect=[httpx.Response(200, json=_files_page(100)), httpx.Response(404, text="gone")]
    )
    gh, http, _ = _client()
    with http, caplog.at_level(logging.WARNING):
        text = gh.get_pull_files_patch("example", "widgets", 7)
    assert isinstance(text, PartialDiff)
    assert text.count("diff --git") == 100
    assert "files_patch_partial" in caplog.text


@pytest.mark.parametrize("failure", [httpx.Response(502), httpx.ReadTimeout("t")])
@respx.mock
def test_get_pull_files_patch_later_transient_failure_propagates(failure):
    _mock_token()
    respx.get(FILES_URL).mock(side_effect=[httpx.Response(200, json=_files_page(100))] + [failure] * 5)
    gh, http, _ = _client()
    with http, pytest.raises(httpx.HTTPError):
        gh.get_pull_files_patch("example", "widgets", 7)


@pytest.mark.parametrize("last,partial", [(100, True), (99, False)])
@respx.mock
def test_get_pull_files_patch_marks_max_pages_as_partial(last, partial):
    _mock_token()
    respx.get(FILES_URL).mock(
        side_effect=[httpx.Response(200, json=_files_page(100)), httpx.Response(200, json=_files_page(last, 100))]
    )
    gh, http, _ = _client()
    with http:
        text = gh.get_pull_files_patch("example", "widgets", 7, max_pages=2)
    assert isinstance(text, PartialDiff) is partial


@respx.mock
def test_partial_file_patch_logs_only_exception_type(caplog):
    _mock_token()
    respx.get(FILES_URL).mock(
        side_effect=[httpx.Response(200, json=_files_page(100)), httpx.Response(404, text="private details")]
    )
    gh, http, _ = _client()
    with http:
        gh.get_pull_files_patch("example", "widgets", 7)
    assert "error=DiffUnavailable" in caplog.text
    assert "private details" not in caplog.text


def _reviewer_error(path=("repository", "pullRequests", "nodes", 0, "reviewRequests", "nodes", 0, "requestedReviewer")):
    return {"type": "FORBIDDEN", "path": list(path), "message": "Resource not accessible by integration"}


@respx.mock
def test_graphql_keeps_data_when_only_requested_reviewers_are_hidden(caplog):
    _mock_token()
    body = {"data": {"ok": True}, "errors": [_reviewer_error(), _reviewer_error()]}
    route = respx.post(GRAPHQL_URL).mock(return_value=httpx.Response(200, json=body))
    gh, http, _ = _client()
    with http, caplog.at_level(logging.WARNING):
        assert gh.graphql("query{}", {}) == {"ok": True}
    assert route.call_count == 1
    assert "graphql_reviewers_hidden count=2" in caplog.text
    assert "not accessible" not in caplog.text


@respx.mock
def test_graphql_hidden_reviewers_on_last_quota_request_is_not_a_rate_limit():
    _mock_token()
    route = respx.post(GRAPHQL_URL).mock(
        return_value=httpx.Response(
            200,
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1100"},
            json={"data": {"ok": True}, "errors": [_reviewer_error()]},
        )
    )
    gh, http, sleeps = _client()
    with http:
        assert gh.graphql("query{}", {}) == {"ok": True}
    assert route.call_count == 1
    assert sleeps == [101.0]


@pytest.mark.parametrize(
    "body",
    [
        {"data": None, "errors": [_reviewer_error()]},
        {"errors": [_reviewer_error()]},
        {"data": {"ok": True}, "errors": []},
        {"data": {"ok": True}, "errors": [_reviewer_error(), _reviewer_error(("repository", "pullRequests"))]},
        {"data": {"ok": True}, "errors": [{"message": "requestedReviewer"}]},
        {"data": {"ok": True}, "errors": [_reviewer_error(())]},
        {"data": {"ok": True}, "errors": ["requestedReviewer"]},
        {"data": {"ok": True}, "errors": [{"path": "requestedReviewer"}]},
    ],
)
@respx.mock
def test_graphql_other_errors_still_raise(body):
    _mock_token()
    respx.post(GRAPHQL_URL).mock(return_value=httpx.Response(200, json=body))
    gh, http, _ = _client()
    with http, pytest.raises(GitHubGraphQLError):
        gh.graphql("query{}", {})


def test_listing_reads_only_merged_pull_requests():
    assert "states: MERGED" in PR_PAGE_QUERY


MOVED_DIFF_URL = "https://api.github.com/repositories/42/pulls/7"


def _moved(url):
    return httpx.Response(301, headers={"location": url})


@respx.mock
def test_get_diff_follows_redirect_of_a_renamed_repository():
    _mock_token()
    respx.get(DIFF_URL).mock(return_value=_moved(MOVED_DIFF_URL))
    target = respx.get(MOVED_DIFF_URL).mock(return_value=httpx.Response(200, text="diff --git a b"))
    gh, http, _ = _client()
    with http:
        assert gh.get_diff("example", "widgets", 7) == "diff --git a b"
    assert target.calls.last.request.headers["authorization"] == "Bearer v1.tok"
    assert "diff" in target.calls.last.request.headers["accept"]


@respx.mock
def test_redirect_to_another_host_does_not_carry_credentials():
    _mock_token()
    respx.get(DIFF_URL).mock(return_value=_moved("https://other.example.com/diff"))
    target = respx.get("https://other.example.com/diff").mock(return_value=httpx.Response(200, text="d"))
    gh, http, _ = _client()
    with http:
        gh.get_diff("example", "widgets", 7)
    assert "authorization" not in target.calls.last.request.headers


@respx.mock
def test_token_request_does_not_follow_redirects():
    respx.post(TOKEN_URL).mock(return_value=_moved("https://other.example.com/token"))
    target = respx.route(host="other.example.com")
    gh, http, _ = _client()
    with http, pytest.raises(httpx.HTTPStatusError):
        gh.get_diff("example", "widgets", 7)
    assert not target.called


@pytest.mark.parametrize("failure", [httpx.Response(502), httpx.ReadTimeout("t")])
@respx.mock
def test_get_diff_failure_after_redirect_is_still_diff_unavailable(failure):
    _mock_token()
    respx.get(DIFF_URL).mock(return_value=_moved(MOVED_DIFF_URL))
    respx.get(MOVED_DIFF_URL).mock(side_effect=[failure] * 5)
    gh, http, _ = _client()
    with http, pytest.raises(DiffUnavailable):
        gh.get_diff("example", "widgets", 7)


@respx.mock
def test_get_pull_files_patch_follows_redirect_and_classifies_the_target():
    _mock_token()
    moved = f"{MOVED_DIFF_URL}/files"
    respx.get(FILES_URL).mock(return_value=_moved(moved))
    respx.get(moved).mock(
        side_effect=[httpx.Response(200, json=_files_page(1)), httpx.Response(404, text="gone")]
    )
    gh, http, _ = _client()
    with http:
        assert gh.get_pull_files_patch("example", "widgets", 7).count("diff --git") == 1
        with pytest.raises(DiffUnavailable):
            gh.get_pull_files_patch("example", "widgets", 7)


@pytest.mark.parametrize(
    "name,warnings", [("example/gadgets", 1), ("Example/Widgets", 0), (None, 0)], ids=["renamed", "case", "absent"]
)
@respx.mock
def test_iter_pr_pages_warns_once_when_the_repository_was_renamed(caplog, name, warnings):
    _mock_token()

    def page(more):
        repository = {"pullRequests": {"pageInfo": {"hasNextPage": more, "endCursor": "C"}, "nodes": []}}
        if name:
            repository["nameWithOwner"] = name
        return httpx.Response(200, json={"data": {"repository": repository}})

    respx.post(GRAPHQL_URL).mock(side_effect=[page(True), page(False)])
    gh, http, _ = _client()
    with http, caplog.at_level(logging.WARNING):
        assert len(list(gh.iter_pr_pages("example", "widgets", None))) == 2
    assert caplog.text.count("repo_renamed configured=example/widgets current=example/gadgets") == warnings
    assert "nameWithOwner" in PR_PAGE_QUERY
