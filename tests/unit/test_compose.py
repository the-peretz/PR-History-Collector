import re
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]


def test_compose_service_boundaries():
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    assert {name for name, spec in services.items() if not spec.get("profiles")} == {"portal"}
    assert services["postgres"]["profiles"] == ["pgvector"]
    assert services["mcp"]["profiles"] == ["mcp"]
    for spec in services.values():
        assert spec["healthcheck"]["test"]
        assert "env_file" not in spec
        assert all(port.startswith("127.0.0.1:") for port in spec.get("ports", []))
    assert "ports" not in services["postgres"]
    assert services["mcp"]["volumes"] == ["history:/history:ro"]
    assert "history:/history" in services["portal"]["volumes"]
    assert "state:/state" in services["portal"]["volumes"]
    for credential, owner in [
        ("OIDC_GOOGLE_WORKSPACE_DOMAIN", "portal"),
        ("OIDC_ADMIN_EMAILS", "portal"),
        ("OIDC_CLIENT_SECRET", "portal"),
        ("GITHUB_PRIVATE_KEY_PEM", "portal"),
        ("OPENAI_API_KEY", "portal"),
        ("GATEWAY_API_KEY", "portal"),
        ("PGVECTOR_DSN", "portal"),
        ("MCP_BEARER_TOKEN", "mcp"),
        ("POSTGRES_PASSWORD", "postgres"),
    ]:
        assert [name for name, spec in services.items() if credential in spec["environment"]] == [owner]


def test_compose_portal_offers_documented_settings():
    documented = set(re.findall(r"^(?:# )?([A-Z][A-Z0-9_]*)=", (ROOT / ".env.example").read_text(), re.M))
    not_for_portal = {
        "POSTGRES_PASSWORD",  # database service
        "REPOS",  # the portal keeps its own repository list
        "FULL_BACKFILL",  # chosen per job
        "INGESTION_PROVIDER",  # Compose uses filesystem storage, without managed ingestion
        "S3_BUCKET",
        "AWS_REGION",  # AWS credentials come from a private override
        "S3_ENDPOINT_URL",
        "KB_ID",
        "KB_DATA_SOURCE_ID",
        "SPEND_LIMIT_USD",
        "MCP_BEARER_TOKEN",  # MCP server and review advisor
        "MCP_HOST",
        "MCP_PORT",
        "MCP_URL",
        "ENABLE_AI_REVIEW",
    }
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    assert documented - not_for_portal - set(services["portal"]["environment"]) == set()


def test_documented_search_override_covers_embedding_providers():
    guide = (ROOT / "deploy/docker/README.md").read_text()
    override = yaml.safe_load(guide.split("### Opt into semantic search")[1].split("```yaml")[1].split("```")[0])
    environment = set(override["services"]["mcp"]["environment"])
    assert {"OPENAI_API_KEY", "OLLAMA_BASE_URL", "GATEWAY_BASE_URL", "GATEWAY_API_KEY"} <= environment


def test_image_build_inputs():
    patterns = (ROOT / ".dockerignore").read_text().splitlines()
    assert patterns[0] == "**"
    for pattern in patterns[1:]:
        if pattern.startswith("!"):
            assert pattern in {"!LICENSE", "!README.md", "!uv.lock", "!pyproject.toml"} or (
                pattern.startswith("!src/") and pattern.endswith((".py", ".html", ".js", ".css"))
            )
    dockerfile = (ROOT / "deploy/docker/Dockerfile").read_text()
    assert "README.md" in dockerfile
    assert "uv sync --frozen" in dockerfile
    assert "USER 10001:10001" in dockerfile


def test_coolify_private_portal():
    config = yaml.safe_load((ROOT / "deploy/docker/coolify.yml").read_text())
    assert set(config["services"]) == {"portal"}
    portal = config["services"]["portal"]
    assert portal["build"]["context"] == "../.."
    assert "ports" not in portal and portal["expose"] == ["8080"]
    assert set(config["volumes"]) == {"state", "history"}
    assert set(portal["volumes"]) == {"state:/state", "history:/history"}
    env = portal["environment"]
    assert env["PORTAL_ORIGIN"].startswith("https://${PORTAL_DOMAIN:?")
    assert env["PORTAL_STATE_DIR"] == "/state/private" and env["DATA_DIR"] == "/history/private"
    assert "PORTAL_BOOTSTRAP_SECRET" not in env
    assert "/healthz" in str(portal["healthcheck"]["test"])
