"""In-cluster batch/v1 runner. Persist names before POST and never replay requests."""

import os
import re
import ssl
from pathlib import Path

import httpx

from collector.repo_config import parse_repo
from .jobs import COMMANDS, worker_command
from .settings import FIELDS, SECRETS, collector_flags
from .state import now
from .worker import DEADLINE_EXIT


TOKEN_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
DEADLINE = 3600
TIMEOUT = "Job exceeded the time limit"
FAILED = "Kubernetes job failed. Check worker configuration and permissions."


def dns_label(value):
    if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", value):
        raise ValueError("Expected a Kubernetes DNS label")
    return value


def worker_env(action, repo, env, secret, keys):
    values = {
        "REPOS": repo,
        "STORAGE_PROVIDER": env.get("STORAGE_PROVIDER", "filesystem"),
        "AWS_EC2_METADATA_DISABLED": "true",
    }
    names = {"AWS_REGION", "JOB_NAME", "TRIGGER", "LEGACY_CI_FIX_MARKER_PREFIX"}
    if values["STORAGE_PROVIDER"] == "s3":
        names.update({"S3_BUCKET", "S3_ENDPOINT_URL"})
    elif values["STORAGE_PROVIDER"] == "filesystem":
        values["DATA_DIR"] = "/history/private"
    else:
        raise ValueError("Invalid storage")
    credentials = set()
    if action in {"collect", "backfill"}:
        values.update(collector_flags(action))
        names.update(
            {
                "GITHUB_APP_ID",
                "GITHUB_INSTALLATION_ID",
                "SINCE_MONTHS",
                "INGESTION_PROVIDER",
                "KB_ID",
                "KB_DATA_SOURCE_ID",
                "SPEND_LIMIT_USD",
            }
        )
        credentials.add("GITHUB_PRIVATE_KEY_PEM")
    else:
        if action.endswith("mine"):
            prefix = "AI"
            names.update(
                {"AI_TIMEOUT_SECONDS", "MINER_METRICS", "MINER_BATCH_SIZE", "MIN_SUPPORT", "CONSOLIDATE_RULES"}
            )
        else:
            prefix = "EMBEDDING"
            names.add("VECTOR_PROVIDER")
            credentials.add("PGVECTOR_DSN")
        names.update(key for key in FIELDS if key.startswith(prefix + "_"))
        provider = env.get(prefix + "_PROVIDER")
        if provider in ("openai", "gateway"):
            credentials.add(provider.upper() + "_API_KEY")
            names.add(provider.upper() + "_BASE_URL")
        if provider == "ollama":
            names.add("OLLAMA_BASE_URL")
    if not credentials <= keys:
        raise ValueError("Missing worker Secret reference")
    values.update({name: env[name] for name in names if name in env})
    return [{"name": name, "value": value} for name, value in sorted(values.items())] + [
        {"name": key, "valueFrom": {"secretKeyRef": {"name": secret, "key": key}}} for key in sorted(credentials)
    ]


class KubernetesRunner:
    def __init__(self):
        namespace = dns_label(os.environ["JOB_NAMESPACE"])
        self.path = f"/apis/batch/v1/namespaces/{namespace}/jobs"
        self.account = dns_label(os.environ["JOB_SERVICE_ACCOUNT"])
        self.image = os.environ["JOB_IMAGE"]
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/@-]{0,511}", self.image):
            raise ValueError("Invalid worker image")
        self.keys = set(filter(None, os.getenv("JOB_SECRET_KEYS", "").split(",")))
        if not self.keys.issubset(SECRETS):
            raise ValueError("Unknown worker Secret key")
        self.secret = dns_label(os.environ["JOB_SECRET"]) if self.keys else ""

    def request(self, method, path, **kwargs):
        # Re-read projected credentials after rotation. Never follow redirects or use proxy settings.
        context = ssl.create_default_context(cafile=str(TOKEN_DIR / "ca.crt"))
        token = (TOKEN_DIR / "token").read_text().strip()
        return httpx.request(
            method,
            "https://kubernetes.default.svc" + path,
            headers={"Authorization": f"Bearer {token}"},
            timeout=5,
            verify=context,
            trust_env=False,
            **kwargs,
        )

    def job(self, name, action, repo, env):
        if action not in COMMANDS or "/".join(parse_repo(repo)) != repo or repo.startswith("-"):
            raise ValueError("Invalid job")
        container = dict(
            name="worker",
            image=self.image,
            command=worker_command("python", action, repo),
            env=worker_env(action, repo, env, self.secret, self.keys),
            securityContext=dict(allowPrivilegeEscalation=False, capabilities={"drop": ["ALL"]}),
        )
        pod = dict(
            serviceAccountName=self.account,
            automountServiceAccountToken=False,
            restartPolicy="Never",
            containers=[container],
            securityContext=dict(
                runAsUser=10001, runAsGroup=10001, runAsNonRoot=True, seccompProfile={"type": "RuntimeDefault"}
            ),
        )
        if env.get("STORAGE_PROVIDER", "filesystem") == "filesystem":
            claim = dns_label(os.environ["JOB_HISTORY_CLAIM"])
            pod["securityContext"].update(fsGroup=10001, fsGroupChangePolicy="OnRootMismatch")
            pod["volumes"] = [dict(name="history", persistentVolumeClaim=dict(claimName=claim))]
            container["volumeMounts"] = [dict(name="history", mountPath="/history")]
        # The portal reads only Job conditions, so the worker's own time limit needs a distinct failure reason.
        codes = dict(containerName="worker", operator="In", values=[DEADLINE_EXIT])
        return dict(
            apiVersion="batch/v1",
            kind="Job",
            metadata=dict(name=dns_label(name)),
            spec=dict(
                backoffLimit=0,
                activeDeadlineSeconds=DEADLINE,
                ttlSecondsAfterFinished=86400,
                podFailurePolicy=dict(rules=[dict(action="FailJob", onExitCodes=codes)]),
                template=dict(spec=pod),
            ),
        )

    def submit(self, state, run_id, name, action, repo, env):
        try:
            spec = self.job(name, action, repo, env)
            response = self.request("POST", self.path, json=spec)
        except httpx.HTTPError:
            # An interrupted POST may have reached the API. Resolve via GET only.
            return
        except (ValueError, KeyError, OSError):
            state.finish(run_id, FAILED)
            return
        if 400 <= response.status_code < 500:
            state.finish(run_id, FAILED)

    def reconcile(self, state):
        with state.connect() as db:
            row = db.execute("""SELECT id, name, started FROM runs JOIN cluster_jobs ON id=run_id
                                WHERE status='running'""").fetchone()
        if not row:
            return
        age = now() - row["started"]
        try:
            response = self.request("GET", self.path + "/" + dns_label(row["name"]))
            if response.status_code == 404 and age > 30:
                return state.finish(row["id"], "Kubernetes job missing")
            if response.is_success:
                for condition in response.json().get("status", {}).get("conditions", []):
                    if condition.get("status") != "True":
                        continue
                    if condition.get("type") == "Complete":
                        return state.finish(row["id"], "")
                    if condition.get("type") == "Failed":
                        timed_out = condition.get("reason") in ("DeadlineExceeded", "PodFailurePolicy")
                        message = TIMEOUT if timed_out else FAILED
                        return state.finish(row["id"], message)
        except (httpx.HTTPError, OSError, ValueError, AttributeError, TypeError):
            # Only Kubernetes can confirm termination. An elapsed deadline alone
            # cannot release the slot while a worker might still be running.
            return
