import json
from contextlib import closing
import signal
import subprocess
import sys
from pathlib import Path
from unittest.mock import ANY, Mock

import boto3
import httpx
import pytest

from collector import __main__ as cli
from collector.config import Config
from test_collector import _node, _page

API = "https://api.github.com"
S3 = {"STORAGE_PROVIDER": "s3", "S3_BUCKET": "sample-bucket"}
KB = {"KB_ID": "kb-example", "KB_DATA_SOURCE_ID": "ds-example"}


@pytest.fixture
def portable(base_env, monkeypatch, tmp_path, s3):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    for name in ("S3_BUCKET", *KB):
        monkeypatch.delenv(name)
    monkeypatch.setenv("REPOS", "example/widgets")
    monkeypatch.setenv("FULL_BACKFILL", "true")
    client = Mock(return_value=s3)
    monkeypatch.setattr(boto3, "client", client)
    return client


@pytest.fixture
def github(respx_mock):
    respx_mock.post(f"{API}/app/installations/987654/access_tokens").respond(
        json={"token": "synthetic", "expires_at": "2099-01-01T00:00:00Z"}
    )
    respx_mock.get(f"{API}/repos/example/widgets/pulls/1").respond(text="+demo")
    return respx_mock.post(f"{API}/graphql")


def page_response(page):
    return httpx.Response(200, json={"data": {"repository": {"pullRequests": page}}})


@pytest.mark.parametrize("explicit", [False, True])
def test_filesystem_restart(portable, github, tmp_path, monkeypatch, capsys, explicit):
    root = tmp_path / "data"
    if explicit:
        root = tmp_path / "private"
        monkeypatch.setenv("DATA_DIR", str(root))
        monkeypatch.setenv("STORAGE_PROVIDER", "filesystem")
        monkeypatch.setenv("INGESTION_PROVIDER", "none")
    # The restart resumes at the saved cursor, then catches up from the first page.
    rest = page_response(_page([_node(1)]))
    github.mock(side_effect=[page_response(_page([], True)), httpx.Response(401), rest, rest])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["run_failed"]
    cli.main()
    summary = json.loads(capsys.readouterr().out)
    assert summary["collected"] == 2 and not summary["run_failed"]
    queries = [c.request.content for c in github.calls if c.request.url.path == "/graphql"]
    assert [json.loads(q)["variables"]["cursor"] for q in queries] == [None, "C1", "C1", None]
    assert (root / "prs/org=example/repo=widgets/year=2026/1.json").is_file()
    assert len(list((root / "_runs").glob("*.json"))) == 2
    portable.assert_not_called()


@pytest.mark.parametrize("endpoint", [None, "https://objects.example.org", "http://127.0.0.1:9000"])
def test_s3_collection_only(portable, github, monkeypatch, s3, endpoint):
    for key, value in S3.items():
        monkeypatch.setenv(key, value)
    if endpoint:
        monkeypatch.setenv("S3_ENDPOINT_URL", endpoint)
    github.mock(return_value=page_response(_page([_node(1)])))
    cli.main()
    portable.assert_called_once_with("s3", region_name="us-east-1", config=ANY, endpoint_url=endpoint)
    assert "kb/org=example/repo=widgets/year=2026/1.md" in s3.objects
    assert not any("spend" in key for key in s3.objects)


@pytest.mark.parametrize(
    "settings",
    [
        {"STORAGE_PROVIDER": "sensitive"},
        {"INGESTION_PROVIDER": ""},
        {"REPOS": None},
        {"GITHUB_APP_ID": " "},
        {"GITHUB_INSTALLATION_ID": "-1"},
        {"GITHUB_PRIVATE_KEY_PEM": ""},
        {"DATA_DIR": " "},
        {"S3_BUCKET": "bucket"},
        {"STORAGE_PROVIDER": "s3"},
        {**S3, "S3_BUCKET": " "},
        {**S3, "DATA_DIR": "data"},
        {**S3, **KB},
        {**KB, "S3_BUCKET": "bucket", "S3_ENDPOINT_URL": "https://example.org"},
        {**KB, "S3_BUCKET": "bucket", "INGESTION_PROVIDER": "bedrock"},
        {**KB, "STORAGE_PROVIDER": "filesystem", "INGESTION_PROVIDER": "bedrock"},
        {**S3, "INGESTION_PROVIDER": "bedrock"},
        {**S3, **KB, "INGESTION_PROVIDER": "bedrock", "S3_ENDPOINT_URL": "https://example.org"},
        *[
            {**S3, "S3_ENDPOINT_URL": url}
            for url in (
                "",
                "http://remote.example",
                "https://sensitive@example.org",
                "https://host/?sensitive",
                "https://host/#sensitive",
                "https://foo:99999",
                "ftp://foo",
                "https://",
                "https://foo bar",
            )
        ],
    ],
)
def test_invalid_before_clients(portable, monkeypatch, settings, caplog, capsys):
    http = Mock()
    monkeypatch.setattr(httpx, "Client", http)
    for key, value in settings.items():
        if value is None:
            monkeypatch.delenv(key)
        else:
            monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code != 0
    output = capsys.readouterr()
    assert "sensitive" not in output.out + output.err + caplog.text
    summary = json.loads(output.out)
    assert summary["run_failed"] is True
    assert summary["error"].startswith("Invalid configuration for ")
    portable.assert_not_called()
    http.assert_not_called()


def test_module_missing_configuration(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "collector"],
        cwd=tmp_path,
        env={"PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert result.stderr == ""
    assert json.loads(result.stdout) == {"run_failed": True, "error": "Invalid configuration for REPOS"}


def test_explicit_managed(base_env, monkeypatch):
    monkeypatch.setenv("STORAGE_PROVIDER", "s3")
    monkeypatch.setenv("INGESTION_PROVIDER", "bedrock")
    assert Config.from_env().ingestion_provider == "bedrock"


def test_service_errors_do_not_leak(caplog):
    cli._report_startup_failure(None, "example", RuntimeError("sensitive"))
    assert "sensitive" not in caplog.text


def test_disabled_ingestion_ignores_spend_limit(portable, monkeypatch):
    monkeypatch.setenv("SPEND_LIMIT_USD", "unused")
    assert Config.from_env().ingestion_provider == "none"


@pytest.mark.parametrize("source", ["global", "service", "profile"])
@pytest.mark.parametrize("managed", [False, True])
def test_implicit_endpoints_ignored(portable, monkeypatch, tmp_path, source, managed):
    monkeypatch.setenv("FULL_BACKFILL", "false")
    monkeypatch.delenv("AWS_IGNORE_CONFIGURED_ENDPOINT_URLS", raising=False)
    override = "https://override.example.org"
    profile = tmp_path / "config"
    profile.write_text(
        "[default]\nservices = overrides\n[services overrides]\n"
        f"s3 =\n  endpoint_url = {override}\n"
        f"cloudwatch =\n  endpoint_url = {override}\n"
        f"bedrock_agent =\n  endpoint_url = {override}\n"
        if source == "profile"
        else "[default]\n"
    )
    monkeypatch.setenv("AWS_CONFIG_FILE", str(profile))
    if source == "global":
        monkeypatch.setenv("AWS_ENDPOINT_URL", override)
    if source == "service":
        for service in ("S3", "CLOUDWATCH", "BEDROCK_AGENT"):
            monkeypatch.setenv(f"AWS_ENDPOINT_URL_{service}", override)
    for key, value in S3.items():
        monkeypatch.setenv(key, value)
    if managed:
        monkeypatch.setenv("INGESTION_PROVIDER", "bedrock")
        for key, value in KB.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr("collector.collector.run", lambda *a, **kw: {"run_failed": False})
    else:
        monkeypatch.setattr("providers.jobs.local.LocalWorker.run", lambda *a: {"run_failed": False})
    session = boto3.Session()
    urls = {}

    def client(name, **kwargs):
        with closing(session.client(name, **kwargs)) as sdk:
            urls[name] = sdk.meta.endpoint_url
        return portable.return_value

    portable.side_effect = client
    cli.main()
    assert set(urls) == ({"cloudwatch", "bedrock-agent", "s3"} if managed else {"s3"})
    assert all(url.endswith(".amazonaws.com") for url in urls.values())
