import io
import json
import os
import socket

import boto3
import httpx
import pytest

from core.ai import Generation
from providers.ai import embedder_from_env, generator_from_env


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in tuple(os.environ):
        if name.startswith(("AI_", "OPENAI_", "GATEWAY_", "OLLAMA_", "EMBEDDING_")):
            monkeypatch.delenv(name)


def configure(env, provider="openai"):
    for prefix in ("AI", "EMBEDDING"):
        env.setenv(prefix + "_PROVIDER", provider)
        env.setenv(prefix + "_MODEL", "demo")
        env.setenv(prefix + "_BUDGET_USD", "0.001")
        env.setenv(prefix + "_INPUT_USD_PER_MILLION", "1")
    env.setenv("AI_OUTPUT_USD_PER_MILLION", "2")
    env.setenv("OPENAI_API_KEY", "synthetic")


def test_disabled(monkeypatch):
    assert generator_from_env() is embedder_from_env() is None
    monkeypatch.setenv("AI_PROVIDER", "ollama")
    with pytest.raises(ValueError):
        generator_from_env()
    monkeypatch.setenv("AI_MODEL", "test")
    assert generator_from_env()
    assert embedder_from_env() is None
    monkeypatch.setenv("OLLAMA_BASE_URL", "https://remote.test/v1")
    with pytest.raises(ValueError):
        generator_from_env()


@pytest.mark.parametrize(
    "url",
    ["http://remote.test", "https://user@host", "http://[::1]remote", "https://host/?private", "https://host\\@other"],
)
def test_endpoint(monkeypatch, url):
    configure(monkeypatch)
    monkeypatch.setenv("OPENAI_BASE_URL", url)
    with pytest.raises(ValueError) as exc:
        generator_from_env()
    assert url not in str(exc.value)


@pytest.mark.parametrize("name", ["AI_BUDGET_USD", "AI_INPUT_USD_PER_MILLION", "AI_OUTPUT_USD_PER_MILLION"])
@pytest.mark.parametrize("value", ["", "0", "NaN", "inf", "-1"])
def test_prices(monkeypatch, name, value):
    configure(monkeypatch)
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        generator_from_env()


def reply():
    return {
        "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1},
    }


def test_reserve_and_settle(monkeypatch, respx_mock):
    configure(monkeypatch)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://demo.test/base")
    route = respx_mock.post("https://demo.test/base/chat/completions").respond(json=reply())
    model = generator_from_env()
    with pytest.raises(RuntimeError):
        model.generate("input", 500)
    assert not route.called
    for _ in range(2):
        assert model.generate("input", 300) == Generation("ok", 2, 1)
    assert route.calls.last.request.headers["Authorization"] == "Bearer synthetic"


def test_inflight(monkeypatch, respx_mock):
    configure(monkeypatch)
    model = generator_from_env()

    def handler(request):
        with pytest.raises(RuntimeError):
            model.generate("input", 300)
        return httpx.Response(200, json=reply())

    route = respx_mock.post().mock(side_effect=handler)
    assert model.generate("input", 300).text == "ok"
    assert route.call_count == 1


@pytest.mark.parametrize(
    "usage", [{}, {"prompt_tokens": True, "completion_tokens": 1}, {"prompt_tokens": 2, "completion_tokens": -1}]
)
def test_unknown_usage_stops_dispatch(monkeypatch, respx_mock, usage):
    configure(monkeypatch)
    route = respx_mock.post().respond(json={**reply(), "usage": usage})
    model = generator_from_env()
    for _ in range(2):
        with pytest.raises(RuntimeError):
            model.generate("input", 5)
    assert route.call_count == 1


def test_incomplete(monkeypatch, respx_mock):
    configure(monkeypatch)
    payload = reply()
    payload["choices"][0]["finish_reason"] = "length"
    respx_mock.post().respond(json=payload)
    with pytest.raises(RuntimeError):
        generator_from_env().generate("input", 5)


@pytest.mark.parametrize("vector", [[], [True], ["1"], [0], [1, 2]])
def test_ollama(monkeypatch, respx_mock, vector):
    monkeypatch.setenv("EMBEDDING_PROVIDER", "ollama")
    monkeypatch.setenv("EMBEDDING_MODEL", "demo")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    route = respx_mock.post("http://127.0.0.1:11434/v1/embeddings").respond(json={"data": [{"embedding": vector}]})
    model = embedder_from_env()
    if vector == [1, 2]:
        assert model.embed("x") == [1.0, 2.0]
    else:
        with pytest.raises(RuntimeError):
            model.embed("x")
    assert "Authorization" not in route.calls.last.request.headers


@pytest.mark.parametrize("status", [200, 500])
def test_private_errors(monkeypatch, respx_mock, caplog, status):
    configure(monkeypatch)
    caplog.set_level("INFO")
    respx_mock.post().mock(
        return_value=httpx.Response(status, text="sensitive", extensions={"reason_phrase": b"private reason"})
    )
    with pytest.raises(RuntimeError) as exc:
        generator_from_env().generate("input", 1)
    for value in ("sensitive", "synthetic", "private reason"):
        assert value not in str(exc.value) + caplog.text
    assert exc.value.__context__ is exc.value.__cause__ is None


def test_bedrock(monkeypatch, mocker):
    configure(monkeypatch, "bedrock")
    client = mocker.patch.object(boto3, "client")
    runtime = client.return_value
    runtime.converse.return_value = {
        "usage": {"inputTokens": 3, "outputTokens": 1},
        "stopReason": "end_turn",
        "output": {"message": {"content": [{"text": "ok"}]}},
    }
    runtime.invoke_model.return_value = {
        "body": io.BytesIO(json.dumps({"embedding": [1.5], "inputTextTokenCount": 2}).encode())
    }
    assert generator_from_env().generate("hi", 2) == Generation("ok", 3, 1)
    assert embedder_from_env().embed("hi") == [1.5]
    assert client.call_args.kwargs["config"].retries["total_max_attempts"] == 1


def test_paid_embeddings_require_usage(monkeypatch, respx_mock):
    configure(monkeypatch)
    route = respx_mock.post().respond(json={"data": [{"embedding": [1]}]})
    model = embedder_from_env()
    for _ in range(2):
        with pytest.raises(RuntimeError):
            model.embed("x")
    assert route.call_count == 1


def test_actual_usage_depletes_balance(monkeypatch, respx_mock):
    configure(monkeypatch)
    monkeypatch.setenv("AI_BUDGET_USD", "0.000135")
    route = respx_mock.post().respond(json=reply())
    model = generator_from_env()
    assert model.generate("x", 2) == Generation("ok", 2, 1)
    with pytest.raises(RuntimeError):
        model.generate("x", 2)
    assert route.call_count == 1


def test_inconsistent_usage(monkeypatch, respx_mock):
    configure(monkeypatch)
    payload = reply()
    payload["usage"]["total_tokens"] = 999
    respx_mock.post().respond(json=payload)
    with pytest.raises(RuntimeError):
        generator_from_env().generate("x", 2)


def test_gateway_routes_models_and_uses_own_key(monkeypatch, respx_mock):
    configure(monkeypatch, "gateway")
    monkeypatch.setenv("GATEWAY_BASE_URL", "https://gateway.example.org/proxy/v1/")
    monkeypatch.setenv("GATEWAY_API_KEY", "gateway-test")
    monkeypatch.setenv("AI_MODEL", "team/chat")
    monkeypatch.setenv("EMBEDDING_MODEL", "team/embed")
    chat = respx_mock.post("https://gateway.example.org/proxy/v1/chat/completions").respond(json=reply())
    embed = respx_mock.post("https://gateway.example.org/proxy/v1/embeddings").respond(
        json={"data": [{"embedding": [1, 2]}], "usage": {"prompt_tokens": 1}}
    )
    assert generator_from_env().generate("review", 10).text == "ok"
    assert embedder_from_env().embed("review") == [1, 2]
    for route, expected in [(chat, "team/chat"), (embed, "team/embed")]:
        request = route.calls.last.request
        assert request.headers["Authorization"] == "Bearer gateway-test"
        assert json.loads(request.content)["model"] == expected


def test_gateway_requires_explicit_config(monkeypatch):
    configure(monkeypatch, "gateway")
    with pytest.raises(ValueError, match="GATEWAY_BASE_URL"):
        generator_from_env()
    monkeypatch.setenv("GATEWAY_BASE_URL", "https://gateway.example.org/v1")
    with pytest.raises(ValueError, match="GATEWAY_API_KEY"):
        embedder_from_env()
    monkeypatch.setenv("GATEWAY_BASE_URL", "http://remote.example.org/v1")
    with pytest.raises(ValueError, match="HTTPS"):
        generator_from_env()


@pytest.mark.parametrize("chat,embedding", [("gateway", "bedrock"), ("bedrock", "gateway")])
def test_mining_and_indexing_mixed_providers(monkeypatch, respx_mock, mocker, chat, embedding):
    from knowledge_base.postgres import Index
    from rules_miner.mining import mine_records, require_model

    configure(monkeypatch, chat)
    monkeypatch.setenv("AI_MODEL", "chat-model")
    monkeypatch.setenv("AI_BUDGET_USD", "1")
    monkeypatch.setenv("GATEWAY_API_KEY", "gateway-test")
    monkeypatch.setenv("GATEWAY_BASE_URL", "https://gateway.example.org/v1")
    monkeypatch.setenv("EMBEDDING_PROVIDER", embedding)
    monkeypatch.setenv("EMBEDDING_MODEL", "embed-model")
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "2")
    monkeypatch.setenv("PGVECTOR_DSN", "unused")
    monkeypatch.setenv("MIN_SUPPORT", "3")
    monkeypatch.setenv("MINER_BATCH_SIZE", "20")
    runtime = mocker.patch.object(boto3, "client").return_value
    text = json.dumps([dict(category="testing", rule="Add tests", pr_numbers=[1, 2, 3])])
    if chat == "gateway":
        payload = reply()
        payload["choices"][0]["message"]["content"] = text
        respx_mock.post("https://gateway.example.org/v1/chat/completions").respond(json=payload)
        runtime.invoke_model.return_value = {
            "body": io.BytesIO(json.dumps({"embedding": [1, 2], "inputTextTokenCount": 2}).encode())
        }
    else:
        runtime.converse.return_value = {
            "usage": {"inputTokens": 3, "outputTokens": 1},
            "stopReason": "end_turn",
            "output": {"message": {"content": [{"text": text}]}},
        }
        respx_mock.post("https://gateway.example.org/v1/embeddings").respond(
            json={"data": [{"embedding": [1, 2]}], "usage": {"prompt_tokens": 1}}
        )
    records = [{"number": n, "reviews": [{"body": "Add tests", "author": "peer"}]} for n in (1, 2, 3)]
    assert mine_records(require_model(), records)[0]["support"] == 3
    assert json.loads(Index().vector("test")) == [1, 2]
    if chat == "gateway":
        assert runtime.invoke_model.call_args.kwargs["modelId"] == "embed-model"
        runtime.converse.assert_not_called()
    else:
        assert runtime.converse.call_args.kwargs["modelId"] == "chat-model"
        runtime.invoke_model.assert_not_called()


def test_bedrock_reads_only_text_blocks(monkeypatch, mocker):
    configure(monkeypatch, "bedrock")
    runtime = mocker.patch.object(boto3, "client").return_value
    reasoning = {"reasoningContent": {"reasoningText": {"text": "thinking", "signature": "synthetic"}}}
    response = {"usage": {"inputTokens": 3, "outputTokens": 1}, "stopReason": "end_turn"}
    runtime.converse.return_value = {**response, "output": {"message": {"content": [reasoning, {"text": "ok"}]}}}
    model = generator_from_env()
    assert model.generate("hi", 2) == Generation("ok", 3, 1)
    runtime.converse.return_value = {**response, "output": {"message": {"content": [reasoning]}}}
    with pytest.raises(RuntimeError):
        model.generate("hi", 2)


@pytest.mark.parametrize(
    "provider,field", [("openai", "max_completion_tokens"), ("gateway", "max_tokens"), ("ollama", "max_tokens")]
)
def test_output_limit_field(monkeypatch, respx_mock, provider, field):
    configure(monkeypatch, provider)
    monkeypatch.setenv("GATEWAY_BASE_URL", "https://gateway.example.org/v1")
    monkeypatch.setenv("GATEWAY_API_KEY", "gateway-test")
    route = respx_mock.post().respond(json=reply())
    generator_from_env().generate("input", 5)
    body = json.loads(route.calls.last.request.content)
    assert body == {"model": "demo", "messages": [{"role": "user", "content": "input"}], field: 5}


def test_request_timeout_reaches_clients(monkeypatch, respx_mock, mocker):
    configure(monkeypatch)
    route = respx_mock.post().respond(json=reply())
    for kwargs, expected in [({}, 60), ({"timeout": 900}, 900)]:
        generator_from_env(**kwargs).generate("input", 5)
        limits = dict(connect=5, read=expected, write=expected, pool=expected)
        assert route.calls.last.request.extensions["timeout"] == limits
    configure(monkeypatch, "bedrock")
    client = mocker.patch.object(boto3, "client")
    for kwargs, expected in [({}, 60), ({"timeout": 900}, 900)]:
        generator_from_env(**kwargs)
        config = client.call_args.kwargs["config"]
        assert (config.connect_timeout, config.read_timeout) == (5, expected)


@pytest.mark.parametrize("raw,expected", [(None, 600), ("", 600), ("1", 1), ("3600", 3600)])
def test_mining_timeout(monkeypatch, mocker, raw, expected):
    from rules_miner.mining import require_model

    configure(monkeypatch, "bedrock")
    if raw is not None:
        monkeypatch.setenv("AI_TIMEOUT_SECONDS", raw)
    client = mocker.patch.object(boto3, "client")
    require_model()
    assert client.call_args.kwargs["config"].read_timeout == expected


@pytest.mark.parametrize("raw", ["0", "3601", "-1", "1.5", "1_0", "ten"])
def test_invalid_mining_timeout(monkeypatch, raw):
    from rules_miner.mining import require_model

    configure(monkeypatch)
    monkeypatch.setenv("AI_TIMEOUT_SECONDS", raw)
    with pytest.raises(ValueError, match="AI_TIMEOUT_SECONDS must be a whole number from 1 to 3600"):
        require_model()


def test_review_and_embeddings_ignore_timeout_setting(monkeypatch, mocker):
    from mcp_server.server import make_tool_impls

    configure(monkeypatch, "bedrock")
    monkeypatch.setenv("AI_TIMEOUT_SECONDS", "900")
    monkeypatch.setenv("ENABLE_AI_REVIEW", "true")
    client = mocker.patch.object(boto3, "client")
    make_tool_impls(mocker.Mock(), mocker.Mock())
    assert client.call_args.kwargs["config"].read_timeout == 60
    embedder_from_env()
    assert client.call_args.kwargs["config"].read_timeout == 60


def test_keepalive_reaches_clients(monkeypatch, respx_mock, mocker):
    # NAT gateways and load balancers drop a connection that stays silent for 350 seconds.
    configure(monkeypatch)
    respx_mock.post().respond(json=reply())
    transport = mocker.spy(httpx.HTTPTransport, "__init__")
    generator_from_env().generate("input", 5)
    options = transport.call_args.kwargs["socket_options"]
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in options
    idle = getattr(socket, "TCP_KEEPIDLE", getattr(socket, "TCP_KEEPALIVE", None))
    for name in (idle, getattr(socket, "TCP_KEEPINTVL", None)):
        if name is not None:
            assert (socket.IPPROTO_TCP, name, 45) in options

    # A real client, so the assertion covers what botocore makes of the settings.
    configure(monkeypatch, "bedrock")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "synthetic")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic")
    session = generator_from_env().runtime._endpoint.http_session
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in session._socket_options
    if idle is not None:
        assert (socket.IPPROTO_TCP, idle, 45) in session._socket_options
