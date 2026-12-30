import json
import shutil
import subprocess

import pytest
import yaml

CHART = "deploy/helm/pr-history-collector"
pytestmark = pytest.mark.skipif(not shutil.which("helm"), reason="Helm required")


def render(**values):
    result = subprocess.run(
        ["helm", "template", "demo", CHART, "-f", "-"],
        text=True,
        input=json.dumps(values),
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    return {d["metadata"]["name"] + d["kind"]: d for d in yaml.safe_load_all(result.stdout) if d}


def test_filesystem():
    docs = render()
    portal = docs["demo-portalDeployment"]["spec"]["template"]["spec"]
    assert portal["securityContext"]["fsGroupChangePolicy"] == "OnRootMismatch"
    assert portal["serviceAccountName"] == "demo-portal"
    assert len(portal["volumes"]) == 2
    assert docs["demo-portalRole"]["rules"] == [dict(apiGroups=["batch"], resources=["jobs"], verbs=["get", "create"])]
    assert "demo-mcpDeployment" not in docs


def test_aws():
    docs = render(
        storage=dict(provider="s3", bucket="sample-bucket", region="eu-west-1"),
        serviceAccounts=dict(worker=dict(annotations={"eks.amazonaws.com/role-arn": "example"})),
        mcp=dict(enabled=True, existingSecret="reader", repos="org/name"),
        env=dict(GITHUB_APP_ID="1", GITHUB_INSTALLATION_ID="2", AI_PROVIDER="openai"),
        existingSecret="credentials",
        secretKeys=["GITHUB_PRIVATE_KEY_PEM", "OPENAI_API_KEY"],
        cronJobs=dict(daily=dict(schedule="0 5 * * *", action="collect", repo="org/name")),
    )
    assert "demo-historyPersistentVolumeClaim" not in docs
    assert docs["demo-workerServiceAccount"]["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] == "example"
    pod = docs["demo-portalDeployment"]["spec"]["template"]["spec"]
    env = {e["name"]: e.get("value") for e in pod["containers"][0]["env"]}
    assert env["JOB_SERVICE_ACCOUNT"] == "demo-worker" and env["JOB_SECRET"] == "credentials"
    assert env["JOB_IMAGE"] == pod["containers"][0]["image"]
    assert env["S3_BUCKET"] == "sample-bucket" and env["AWS_REGION"] == "eu-west-1"
    cron = docs["demo-dailyCronJob"]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    assert cron["serviceAccountName"] == "demo-worker" and not cron["automountServiceAccountToken"]
    assert "GITHUB_PRIVATE_KEY_PEM" in str(cron) and "OPENAI_API_KEY" not in str(cron)
    reader = docs["demo-mcpDeployment"]["spec"]["template"]["spec"]
    assert "MCP_BEARER_TOKEN" in str(reader) and "GITHUB" not in str(reader)
    for spec in [cron, pod, reader]:
        assert spec["securityContext"]["runAsNonRoot"]
        assert not spec["containers"][0]["securityContext"]["allowPrivilegeEscalation"]


@pytest.mark.parametrize(
    "values",
    [
        {"env": {"OPENAI_API_KEY": "invalid"}},
        {"secretKeys": ["OIDC_CLIENT_SECRET"], "existingSecret": "demo"},
        {"storage": {"provider": "s3"}},
        {"mcp": {"aiReview": "false"}},
        {"cronJobs": {"daily": {"action": "exec", "repo": "org/name", "schedule": "* * * * *"}}},
    ],
)
def test_invalid(values):
    with pytest.raises(AssertionError):
        render(**values)


def test_private_directories():
    docs = render()
    (init,) = docs["demo-portalDeployment"]["spec"]["template"]["spec"]["initContainers"]
    assert "0o700" in str(init["command"]) and "/state/private" in str(init["command"])
    assert "/history/private" in str(init["command"])
    aws = render(storage=dict(provider="s3", bucket="sample-bucket"))
    (init,) = aws["demo-portalDeployment"]["spec"]["template"]["spec"]["initContainers"]
    assert "/history/private" not in str(init)


def mcp_env(settings, **flags):
    docs = render(
        storage=dict(provider="s3", bucket="history"),
        mcp=dict(enabled=True, existingSecret="reader", repos="org/name", **flags),
        env=settings,
    )
    (container,) = docs["demo-mcpDeployment"]["spec"]["template"]["spec"]["containers"]
    return {entry["name"]: entry for entry in container["env"]}


def test_explicit_mcp_bedrock():
    settings = dict(
        VECTOR_PROVIDER="bedrock",
        INGESTION_PROVIDER="bedrock",
        KB_ID="kb",
        KB_DATA_SOURCE_ID="ds",
        AI_PROVIDER="bedrock",
        AI_MODEL="model",
        AI_BUDGET_USD="1",
        AI_INPUT_USD_PER_MILLION="1",
        AI_OUTPUT_USD_PER_MILLION="1",
    )
    assert not set(mcp_env(settings)).intersection(settings)
    env = mcp_env(settings, search=True)
    assert env["KB_ID"]["value"] == "kb" and "AI_PROVIDER" not in env
    env = mcp_env(settings, aiReview=True)
    assert env["ENABLE_AI_REVIEW"]["value"] == "true" and "VECTOR_PROVIDER" not in env
    env = mcp_env(settings, aiReview=True, search=True)
    assert all(env[key]["value"] == value for key, value in settings.items())
    assert [key for key, item in env.items() if "valueFrom" in item] == ["MCP_BEARER_TOKEN"]


def test_explicit_mcp_pgvector():
    settings = dict(
        VECTOR_PROVIDER="pgvector",
        EMBEDDING_PROVIDER="openai",
        EMBEDDING_MODEL="embed",
        EMBEDDING_DIMENSIONS="256",
        EMBEDDING_BUDGET_USD="1",
        EMBEDDING_INPUT_USD_PER_MILLION="2",
        OPENAI_BASE_URL="https://example.org/v1",
    )
    env = mcp_env(settings, search=True)
    assert all(env[key]["value"] == value for key, value in settings.items())
    for key in ["PGVECTOR_DSN", "OPENAI_API_KEY"]:
        assert env[key]["valueFrom"]["secretKeyRef"] == dict(name="reader", key=key)


def test_optional_operator_services():
    docs = render(
        existingSecret="worker-credentials",
        secretKeys=["GITHUB_PRIVATE_KEY_PEM"],
        portal=dict(origin="https://history.example.org", verifyGithub=True, accountCosts=True),
        endpoints=dict(portal=dict(host="history.example.org", ingressClass="private", tlsSecret="tls-cert")),
        externalSecrets=dict(worker=dict(store="history", keys={"GITHUB_PRIVATE_KEY_PEM": "app-key"})),
        jobPolicy=True,
    )
    env = docs["demo-portalDeployment"]["spec"]["template"]["spec"]["containers"][0]["env"]
    assert "GITHUB_PRIVATE_KEY_PEM" in {e["name"] for e in env}
    assert docs["demo-portalIngress"]["spec"]["tls"][0]["secretName"] == "tls-cert"
    assert docs["worker-credentialsExternalSecret"]["spec"]["data"][0]["remoteRef"]["key"] == "app-key"
    policy = docs["default-demo-jobsValidatingAdmissionPolicy"]["spec"]
    assert policy["failurePolicy"] == "Fail" and "default:demo-portal" in policy["matchConditions"][0]["expression"]
    assert docs["default-demo-jobsValidatingAdmissionPolicyBinding"]["spec"]["validationActions"] == ["Deny"]


def test_gateway_credentials():
    settings = dict(
        AI_PROVIDER="gateway",
        AI_MODEL="team/chat",
        AI_BUDGET_USD="1",
        AI_INPUT_USD_PER_MILLION="1",
        AI_OUTPUT_USD_PER_MILLION="1",
        GATEWAY_BASE_URL="https://gateway.example.org/v1",
    )
    env = mcp_env(settings, aiReview=True)
    assert env["GATEWAY_API_KEY"]["valueFrom"]["secretKeyRef"] == dict(name="reader", key="GATEWAY_API_KEY")
    assert env["GATEWAY_BASE_URL"]["value"] == settings["GATEWAY_BASE_URL"]
    docs = render(
        env=dict(settings, AI_TIMEOUT_SECONDS="900"),
        existingSecret="worker",
        secretKeys=["GATEWAY_API_KEY"],
        cronJobs=dict(mine=dict(schedule="0 1 * * *", action="mine", repo="org/name")),
    )
    cron = str(docs["demo-mineCronJob"])
    assert "GATEWAY_API_KEY" in cron and settings["GATEWAY_BASE_URL"] in cron and "OPENAI_API_KEY" not in cron
    assert "AI_TIMEOUT_SECONDS" in cron


def test_registry():
    docs = render(
        sharedRegistry=True,
        mcp=dict(enabled=True, existingSecret="reader"),
        cronJobs=dict(daily=dict(schedule="0 5 * * *", action="mine")),
        env=dict(AI_PROVIDER="ollama"),
    )
    cron = docs["demo-dailyCronJob"]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    assert "REPOS" not in str(cron)
    for spec in [cron, docs["demo-portalDeployment"], docs["demo-mcpDeployment"]]:
        assert "SHARED_REGISTRY" in str(spec)


def test_legacy_ci_marker_reaches_workers_only():
    key = "LEGACY_CI_FIX_MARKER_PREFIX"
    marker = "<!-- old-build v"
    docs = render(
        env={key: marker},
        existingSecret="credentials",
        secretKeys=["GITHUB_PRIVATE_KEY_PEM", "PGVECTOR_DSN"],
        mcp=dict(enabled=True, existingSecret="reader", repos="org/name"),
        cronJobs={
            action: dict(schedule="0 5 * * *", action=action, repo="org/name")
            for action in ("collect", "mine", "index")
        },
    )
    assert key not in str(docs["demo-mcpDeployment"])
    for spec in [docs["demo-portalDeployment"]["spec"]] + [
        docs[f"demo-{action}CronJob"]["spec"]["jobTemplate"]["spec"] for action in ("collect", "mine", "index")
    ]:
        (container,) = spec["template"]["spec"]["containers"]
        assert {"name": key, "value": marker} in container["env"]


def test_workspace_portal():
    settings = dict(
        OIDC_GOOGLE_WORKSPACE_DOMAIN="example.org",
        OIDC_ADMIN_EMAILS="admin@example.org",
        OIDC_ISSUER="https://accounts.google.com",
        OIDC_CLIENT_ID="client",
    )
    docs = render(portal=dict(oidc=settings, auth="oidc", origin="https://portal.example.org", existingSecret="login"))
    env = docs["demo-portalDeployment"]["spec"]["template"]["spec"]["containers"][0]["env"]
    by_name = {item["name"]: item for item in env}
    assert all(by_name[key]["value"] == value for key, value in settings.items())
    assert by_name["OIDC_CLIENT_SECRET"]["valueFrom"]["secretKeyRef"]["name"] == "login"


def test_private_alb_and_secret_store():
    defaults = render()
    assert not any(k.endswith(("Ingress", "SecretStore", "ExternalSecret")) for k in defaults)
    route = dict(
        host="history.example.org",
        ingressClass="alb",
        albGroup="history",
        certificateArn="arn:aws:acm:us-east-1:123456789012:certificate/example",
    )
    docs = render(
        portal=dict(origin="https://history.example.org"),
        endpoints=dict(portal=route),
        awsSecretStore=dict(
            serviceAccount="archive-sync", region="us-east-1", roleArn="arn:aws:iam::123456789012:role/sync"
        ),
        externalSecrets=dict(worker=dict(store="archive-sync", keys={"GITHUB_PRIVATE_KEY_PEM": "archive/key"})),
        existingSecret="archive-worker",
        secretKeys=["GITHUB_PRIVATE_KEY_PEM"],
    )
    ingress = docs["demo-portalIngress"]
    assert "tls" not in ingress["spec"]
    annotations = ingress["metadata"]["annotations"]
    assert annotations["alb.ingress.kubernetes.io/certificate-arn"] == route["certificateArn"]
    assert annotations["alb.ingress.kubernetes.io/scheme"] == "internal"
    assert annotations["alb.ingress.kubernetes.io/listen-ports"] == '[{"HTTPS":443}]'
    aws = docs["archive-syncSecretStore"]["spec"]["provider"]["aws"]
    assert aws["auth"]["jwt"]["serviceAccountRef"]["name"] == "archive-sync"
    assert docs["archive-syncServiceAccount"]["metadata"]["annotations"]["eks.amazonaws.com/role-arn"].endswith("/sync")
    assert docs["archive-workerExternalSecret"]["spec"]["secretStoreRef"]["name"] == "archive-sync"
    with pytest.raises(AssertionError):
        render(portal=dict(origin="https://history.example.org"), endpoints=dict(portal={**route, "tlsSecret": "tls"}))
