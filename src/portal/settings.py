import os
import re

from fastapi import HTTPException

from collector.config import ConfigError, parse_bedrock_id, parse_spend_limit_usd, storage_options
from providers.ai import _endpoint
from providers.storage import StorageConfig
from .auth import secret
from .jobs import COMMANDS


MODELS = ["none", "openai", "gateway", "ollama", "bedrock"]
CHOICES = {
    "AI_PROVIDER": MODELS,
    "EMBEDDING_PROVIDER": MODELS,
    "VECTOR_PROVIDER": ["none", "pgvector", "bedrock"],
}
RATES = {
    "AI_BUDGET_USD",
    "AI_INPUT_USD_PER_MILLION",
    "AI_OUTPUT_USD_PER_MILLION",
    "EMBEDDING_BUDGET_USD",
    "EMBEDDING_INPUT_USD_PER_MILLION",
}
NUMBERS = {"GITHUB_APP_ID", "GITHUB_INSTALLATION_ID", "SINCE_MONTHS", "EMBEDDING_DIMENSIONS"}
FIELDS = sorted({*CHOICES, *RATES, *NUMBERS, "AI_MODEL", "EMBEDDING_MODEL"})
SECRETS = ("GITHUB_PRIVATE_KEY_PEM", "OPENAI_API_KEY", "GATEWAY_API_KEY", "PGVECTOR_DSN")


def valid(name, value):
    if name in CHOICES:
        return value in CHOICES[name]
    if not value:
        return True
    if name in NUMBERS:
        return (
            re.fullmatch("[1-9][0-9]{0,17}", value)
            and (name != "EMBEDDING_DIMENSIONS" or int(value) <= 16000)
            and (name != "SINCE_MONTHS" or int(value) <= 1200)
        )
    if name in RATES:
        return re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,16})?", value) and float(value) > 0
    return re.fullmatch(r"[a-zA-Z0-9_.:/-]{1,160}", value)


def save(db, updates):
    for name, value in updates.items():
        if name not in FIELDS:
            raise HTTPException(422, "Unknown or operator-only setting")
        if not valid(name, value):
            raise HTTPException(422, "Invalid " + name)
    db.executemany("INSERT OR REPLACE INTO settings VALUES (?,?)", updates.items())


def storage():
    provider = os.getenv("STORAGE_PROVIDER", "filesystem")
    if provider not in ("filesystem", "s3"):
        raise ValueError
    return StorageConfig(**storage_options(provider))


def settings(db):
    saved = dict(db.execute("SELECT name,value FROM settings"))
    values = {
        key: saved.get(key, os.getenv(key, "none" if key in CHOICES else "36" if key == "SINCE_MONTHS" else ""))
        for key in FIELDS
    }
    if os.getenv("PORTAL_RUNNER") == "kubernetes":
        keys = os.getenv("JOB_SECRET_KEYS", "").split(",")
        present = {name: name in keys for name in SECRETS}
    else:
        present = {name: bool(secret(name)) for name in SECRETS}
    missing = {}
    common = []
    try:
        storage()
    except ValueError as error:
        common.append(str(error).split()[0] if str(error) else "STORAGE_PROVIDER")
    for action in COMMANDS:
        required = []
        invalid = common.copy()
        if action in {"collect", "backfill"}:
            required.extend(["GITHUB_APP_ID", "GITHUB_INSTALLATION_ID", "GITHUB_PRIVATE_KEY_PEM", "SINCE_MONTHS"])
            ingestion = os.getenv("INGESTION_PROVIDER", "none")
            if ingestion == "bedrock":
                if os.getenv("STORAGE_PROVIDER") != "s3" or os.getenv("S3_ENDPOINT_URL"):
                    invalid.append("STORAGE_PROVIDER")
                for field in ("KB_ID", "KB_DATA_SOURCE_ID"):
                    try:
                        parse_bedrock_id(field, os.getenv(field, ""))
                    except ConfigError:
                        invalid.append(field)
                try:
                    parse_spend_limit_usd("SPEND_LIMIT_USD", os.getenv("SPEND_LIMIT_USD", "250"))
                except ConfigError:
                    invalid.append("SPEND_LIMIT_USD")
            elif ingestion != "none":
                invalid.append("INGESTION_PROVIDER")
        else:
            prefix = "AI" if action.endswith("mine") else "EMBEDDING"
            if prefix == "EMBEDDING":
                if values["VECTOR_PROVIDER"] != "pgvector":
                    invalid.append("VECTOR_PROVIDER")
                required.extend(["PGVECTOR_DSN", "EMBEDDING_DIMENSIONS"])
            provider = values[prefix + "_PROVIDER"]
            if provider not in MODELS[1:]:
                invalid.append(prefix + "_PROVIDER")
            else:
                required.append(prefix + "_MODEL")
                if provider in ("openai", "gateway"):
                    required.append(provider.upper() + "_API_KEY")
                local = False
                if provider in ("openai", "gateway", "ollama"):
                    try:
                        _, local = _endpoint(provider)
                    except ValueError:
                        invalid.append(provider.upper() + "_BASE_URL")
                if provider != "ollama" or not local:
                    required.extend(sorted(key for key in RATES if key.startswith(prefix + "_")))
        missing[action] = invalid + [
            key for key in required if not (present.get(key) or (values.get(key) and valid(key, values[key])))
        ]
    return dict(
        values=values,
        choices=CHOICES,
        secrets=present,
        missing=missing,
        storage=os.getenv("STORAGE_PROVIDER", "filesystem"),
        ingestion=os.getenv("INGESTION_PROVIDER", "none"),
    )


def collector_flags(action):
    return dict(FULL_BACKFILL=str(action == "backfill").lower(), COLLECTOR_STRICT_EXIT="1", COLLECTOR_PORTAL_JOB="1")


def environment(action, repo, config):
    names = {
        "HOME",
        "PATH",
        "LANG",
        "AWS_REGION",
        "AWS_PROFILE",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_ROLE_ARN",
        "AWS_DEFAULT_REGION",
        "AWS_CONFIG_FILE",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_EC2_METADATA_DISABLED",
        "STORAGE_PROVIDER",
        "LEGACY_CI_FIX_MARKER_PREFIX",
    }
    names.update({"S3_BUCKET", "S3_ENDPOINT_URL"} if config["storage"] == "s3" else {"DATA_DIR"})
    credentials = []
    if action in ("collect", "backfill"):
        credentials.append("GITHUB_PRIVATE_KEY_PEM")
        if config["ingestion"] == "bedrock":
            names.update({"INGESTION_PROVIDER", "KB_ID", "KB_DATA_SOURCE_ID", "SPEND_LIMIT_USD"})
    else:
        names.update({"MINER_BATCH_SIZE", "MIN_SUPPORT", "CONSOLIDATE_RULES"})
        prefix = "AI" if action.endswith("mine") else "EMBEDDING"
        if prefix == "AI":
            names.update({"MINER_METRICS", "AI_TIMEOUT_SECONDS"})
        if prefix == "EMBEDDING":
            credentials.append("PGVECTOR_DSN")
        provider = config["values"][prefix + "_PROVIDER"]
        if provider in ("openai", "gateway", "ollama"):
            names.add(provider.upper() + "_BASE_URL")
        if provider in ("openai", "gateway"):
            credentials.append(provider.upper() + "_API_KEY")
    env = {key: os.environ[key] for key in names if os.getenv(key)}
    env.update({k: v for k, v in config["values"].items() if v})
    if os.getenv("PORTAL_RUNNER") != "kubernetes":
        env.update({key: secret(key) for key in credentials})
    if action in ("collect", "backfill"):
        env.update(collector_flags(action))
    return dict(env, REPOS=repo)
