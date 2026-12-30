import json
import math
import os
import re
import socket
from urllib.parse import urlsplit

import httpx

from core.ai import Embedder, Generation, Generator
from .budget import Budget

# Interactive review and embeddings keep this limit: the review advisor itself gives up after 80 seconds.
REQUEST_TIMEOUT = 60
# Replies are not streamed, and AWS NAT gateways and load balancers drop connections idle for 350 seconds.
KEEPALIVE_SECONDS = 45


def _socket_options() -> list[tuple[int, int, int]]:
    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    # macOS names the idle time TCP_KEEPALIVE.
    idle = "TCP_KEEPIDLE" if hasattr(socket, "TCP_KEEPIDLE") else "TCP_KEEPALIVE"
    for name in (idle, "TCP_KEEPINTVL"):
        if hasattr(socket, name):
            options.append((socket.IPPROTO_TCP, getattr(socket, name), KEEPALIVE_SECONDS))
    return options


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"{name} is required")
    return value


def batch_timeout() -> int:
    """Seconds mining and evaluation wait for one reply, which can run to thousands of tokens."""
    raw = os.getenv("AI_TIMEOUT_SECONDS", "").strip() or "600"
    if not re.fullmatch(r"[0-9]{1,4}", raw) or not 1 <= int(raw) <= 3600:
        raise ValueError("AI_TIMEOUT_SECONDS must be a whole number from 1 to 3600")
    return int(raw)


def _endpoint(provider: str) -> tuple[str, bool]:
    default = "https://api.openai.com/v1" if provider == "openai" else "http://127.0.0.1:11434/v1"
    raw = _required("GATEWAY_BASE_URL") if provider == "gateway" else os.getenv(provider.upper() + "_BASE_URL", default)
    try:
        parsed = urlsplit(raw)
        if (
            re.fullmatch(r"https?://(?:[a-zA-Z0-9][a-zA-Z0-9.-]*|\[::1\])(?::[0-9]+)?(?:/[a-zA-Z0-9._~/-]*)?", raw)
            and parsed.port != 0
            and not set(parsed.path.split("/")) & {".", ".."}
        ):
            local = parsed.hostname in ("127.0.0.1", "localhost", "::1")
            if local or parsed.scheme == "https":
                return raw.rstrip("/"), local
    except ValueError:
        pass
    raise ValueError("Expected HTTPS or loopback HTTP model endpoint")


def _count(value: int) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("Invalid token count")
    return value


def _usage(usage: dict, *, bedrock: bool = False, embedding: bool = False) -> tuple[int, int]:
    inputs = _count(usage["inputTokens" if bedrock else "prompt_tokens"])
    outputs = 0 if embedding else _count(usage["outputTokens" if bedrock else "completion_tokens"])
    total = "totalTokens" if bedrock else "total_tokens"
    if total in usage and _count(usage[total]) != inputs + outputs:
        raise ValueError("Inconsistent usage")
    return inputs, outputs


def _vector(values: list) -> list[float]:
    if (
        not isinstance(values, list)
        or not any(values)
        or not all(type(v) in (int, float) and math.isfinite(v) for v in values)
    ):
        raise ValueError("Invalid vector")
    return [float(v) for v in values]


class _Model:
    def __init__(self, provider: str, prefix: str, timeout: int = REQUEST_TIMEOUT):
        self.timeout = timeout
        self.model = _required(prefix + "_MODEL")
        self.headers = {}
        self.runtime = None
        # OpenAI's reasoning models reject max_tokens. Gateways and Ollama commonly know only that name.
        self.limit_field = "max_completion_tokens" if provider == "openai" else "max_tokens"
        if provider == "bedrock":
            self.budget = Budget(prefix)
            import boto3
            from botocore.config import Config

            # Older botocore has no idle setting and leaves it to the operating system.
            keepalive = {"tcp_keepalive": True}
            if "tcp_keepalive_idle" in Config.OPTION_DEFAULTS:
                keepalive.update(tcp_keepalive_idle=KEEPALIVE_SECONDS, tcp_keepalive_interval=KEEPALIVE_SECONDS)

            try:
                self.runtime = boto3.client(
                    "bedrock-runtime",
                    region_name=os.getenv("AWS_REGION", "us-east-1"),
                    config=Config(
                        connect_timeout=5,
                        read_timeout=timeout,
                        retries={"total_max_attempts": 1},
                        ignore_configured_endpoint_urls=True,
                        **keepalive,
                    ),
                )
            except Exception:
                raise RuntimeError("Cannot initialize model client") from None
        elif provider in ("openai", "gateway", "ollama"):
            self.base, local = _endpoint(provider)
            self.budget = None if provider == "ollama" and local else Budget(prefix)
            if provider in ("openai", "gateway"):
                self.headers["Authorization"] = "Bearer " + _required(provider.upper() + "_API_KEY")
        else:
            raise ValueError("Unsupported model provider")

    def _post(self, path: str, **body) -> dict:
        # The high-level client logs the remote reason phrase at INFO.
        # Use a single transport request without proxies, retries or redirects.
        request = httpx.Request(
            "POST",
            self.base + path,
            headers=self.headers,
            json={"model": self.model, **body},
            extensions={"timeout": httpx.Timeout(self.timeout, connect=5).as_dict()},
        )
        with httpx.HTTPTransport(trust_env=False, retries=0, socket_options=_socket_options()) as transport:
            response = transport.handle_request(request)
            try:
                if not response.is_success:
                    raise ValueError
                response.read()
                return response.json()
            finally:
                response.close()

    def _generation(self, prompt: str, maximum: int) -> Generation:
        if self.runtime is not None:
            result = self.runtime.converse(
                modelId=self.model,
                messages=[{"role": "user", "content": [{"text": prompt}]}],
                inferenceConfig={"maxTokens": maximum},
            )
            if result["stopReason"] != "end_turn":
                raise ValueError
            # Reasoning models put blocks without text ahead of the answer.
            text = "".join(block["text"] for block in result["output"]["message"]["content"] if "text" in block)
            inputs, outputs = _usage(result["usage"], bedrock=True)
        else:
            messages = [{"role": "user", "content": prompt}]
            result = self._post("/chat/completions", messages=messages, **{self.limit_field: maximum})
            (choice,) = result["choices"]
            if choice["finish_reason"] != "stop" or choice["message"].get("refusal"):
                raise ValueError
            text = choice["message"]["content"]
            inputs, outputs = _usage(result["usage"]) if self.budget or "usage" in result else (0, 0)
        if not isinstance(text, str) or not text.strip() or outputs > maximum:
            raise ValueError
        return Generation(text, inputs, outputs)

    def _embedding(self, text: str) -> tuple[list[float], int]:
        if self.runtime is not None:
            result = self.runtime.invoke_model(
                modelId=self.model,
                body=json.dumps({"inputText": text}),
                contentType="application/json",
                accept="application/json",
            )
            payload = json.loads(result["body"].read())
            return _vector(payload["embedding"]), _count(payload["inputTextTokenCount"])
        result = self._post("/embeddings", input=text)
        (item,) = result["data"]
        return _vector(item["embedding"]), _usage(result["usage"], embedding=True)[0] if self.budget else 0

    def _call(self, text: str, maximum: int = 0):
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Model input is required")
        reserved = self.budget.reserve(text, maximum) if self.budget else None
        try:
            if maximum:
                result = self._generation(text, maximum)
                inputs, outputs = result.input_tokens, result.output_tokens
            else:
                result, inputs = self._embedding(text)
                outputs = 0
            if self.budget:
                self.budget.settle(reserved, inputs, outputs)
            return result
        except BaseException as exc:
            if self.budget:
                self.budget.halt()
            if not isinstance(exc, Exception):
                raise
        # Raise outside the handler so even __context__ cannot expose provider data.
        raise RuntimeError("Model request failed or returned invalid data")


class _Generator(_Model):
    def generate(self, prompt: str, max_tokens: int) -> Generation:
        return self._call(prompt, _count(max_tokens))


class _Embedder(_Model):
    def embed(self, text: str) -> list[float]:
        return self._call(text)


def generator_from_env(*, timeout: int = REQUEST_TIMEOUT) -> Generator | None:
    provider = os.getenv("AI_PROVIDER", "none")
    return None if provider == "none" else _Generator(provider, "AI", timeout)


def embedder_from_env() -> Embedder | None:
    provider = os.getenv("EMBEDDING_PROVIDER", "none")
    return None if provider == "none" else _Embedder(provider, "EMBEDDING")
