from __future__ import annotations
import datetime as dt
import json
import logging
import os
import signal
import sys
from contextlib import ExitStack

from providers.storage import aws_client as _aws_client, make_store as _portable_store

from . import metrics
from .config import DEFAULT_AWS_REGION, Config, ConfigError, legacy_managed_env
from .repo_config import REPOS_CONFIG_KEY, load_repo_config, set_repo_state
from .run_lock import acquire_collector_lock, release_collector_lock
from .run_record import recorder_from_env
from .spend_guard import SpendGuard
from .spend_state import SpendState

log = logging.getLogger("collector.__main__")
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
SIGTERM_EXIT_CODE = 143
COST_BASIS = "embedding_estimate"


def _stop_on_sigterm(signum, frame) -> None:
    raise SystemExit(SIGTERM_EXIT_CODE)


def _cloudwatch_client(region: str):
    try:
        return _aws_client("cloudwatch", region), None
    except Exception as exc:
        log.error("cloudwatch_client_failed error=%s", type(exc).__name__)
        return None, exc


def _safe_startup_error(exc: BaseException) -> BaseException:
    from botocore.exceptions import BotoCoreError, ClientError, InvalidRegionError, ParamValidationError

    if isinstance(exc, InvalidRegionError):
        return ConfigError("Invalid configuration for AWS_REGION")
    if isinstance(exc, ParamValidationError):
        return ConfigError("Invalid AWS request parameters during startup. Check S3_BUCKET and AWS_REGION")
    if isinstance(exc, (BotoCoreError, ClientError)):
        return RuntimeError(f"AWS startup failed ({type(exc).__name__})")
    return exc


def _report_startup_failure(cw, namespace: str, exc: BaseException) -> None:
    detail = str(exc) if isinstance(exc, ConfigError) else ""
    if isinstance(exc, KeyError) and exc.args == ("GITHUB_PRIVATE_KEY_PEM",):
        detail = "GITHUB_PRIVATE_KEY_PEM"
    log.error("startup_failed error=%s %s", type(exc).__name__, detail)
    if cw is None:
        return
    try:
        metrics.emit_many(cw, namespace, [("RunFailed", 1.0, "Count")])
    except Exception as emit_exc:
        log.error("metrics_emit_failed error=%s", type(emit_exc).__name__)


def _run_cost(guard: SpendGuard, seeded_tokens: int) -> float:
    return (guard.tokens - seeded_tokens) / 1000.0 * guard.rate_per_1k


def _read_config() -> Config:
    try:
        return Config.from_env()
    except ConfigError as exc:
        # Both validation messages and chained parser errors can contain raw input.
        variable = str(exc).partition(" ")[0].removesuffix(":")
        if variable in {
            "REPOS",
            "STORAGE_PROVIDER",
            "INGESTION_PROVIDER",
            "S3_BUCKET",
            "S3_ENDPOINT_URL",
            "DATA_DIR",
            "FULL_BACKFILL",
            "GITHUB_APP_ID",
            "GITHUB_PRIVATE_KEY_PEM",
            "SPEND_LIMIT_USD",
            "SINCE_MONTHS",
            "GITHUB_INSTALLATION_ID",
            "KB_ID",
            "KB_DATA_SOURCE_ID",
        }:
            raise ConfigError(f"Invalid configuration for {variable}") from None
        raise ConfigError("Invalid collector configuration") from None


def _github_client(cfg: Config, http):
    from .github_auth import TokenProvider
    from .github_client import GitHubClient

    tp = TokenProvider(cfg.github_app_id, cfg.github_installation_id, cfg.github_private_key_pem, http)
    return GitHubClient(tp, http)


def _portable(cfg: Config) -> None:
    import httpx
    from providers.jobs.local import LocalWorker

    try:
        worker = LocalWorker(_portable_store(cfg))
        with httpx.Client(timeout=30) as http:
            now_iso = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
            summary = worker.run(cfg, _github_client(cfg, http), now_iso)
    except Exception as exc:
        log.error("collection_failed error=%s", type(exc).__name__)
        summary = {"run_failed": True}
    print(json.dumps(summary))
    if summary["run_failed"]:
        sys.exit(1)


def main() -> None:
    # The portal worker installs its own handler, which also bounds cleanup. Keep it.
    if signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
        signal.signal(signal.SIGTERM, _stop_on_sigterm)
    # Established AWS deployments report even configuration failures to CloudWatch.
    try:
        cfg = None if legacy_managed_env() else _read_config()
    except ConfigError as exc:
        print(json.dumps({"run_failed": True, "error": str(exc)}))
        raise SystemExit(1) from None
    if cfg is not None and cfg.ingestion_provider == "none":
        logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format=LOG_FORMAT)
        return _portable(cfg)
    _managed(cfg)


def _managed(cfg: Config | None) -> None:
    import httpx

    from .collector import NAMESPACE, run
    from .ingestion import Ingestion
    from .redact import redact
    from .storage import Storage

    logging.basicConfig(stream=sys.stdout, level=logging.INFO, format=LOG_FORMAT)
    cw, cw_error = _cloudwatch_client(os.environ.get("AWS_REGION", DEFAULT_AWS_REGION))
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    with ExitStack() as stack:
        try:
            if cfg is None:
                cfg = _read_config()
            if cw_error is not None:
                raise cw_error
            http = stack.enter_context(httpx.Client(timeout=30))
            gh = _github_client(cfg, http)
            s3 = _aws_client("s3", cfg.aws_region)
            agent = _aws_client("bedrock-agent", cfg.aws_region)
            spend_state = SpendState(s3, cfg.s3_bucket)
            seeded_tokens = spend_state.read_pending_tokens()
            guard = SpendGuard(cfg.spend_limit_usd, initial_tokens=seeded_tokens)
            if cfg.repos_from_lake:
                try:
                    entries, _ = load_repo_config(s3, cfg.s3_bucket)
                except ConfigError:
                    raise ConfigError(f"Invalid or missing repository configuration in {REPOS_CONFIG_KEY}") from None
                cfg.repos = [e.full_name for e in entries if e.state == "active"]
                if not cfg.repos:
                    raise ConfigError(f"no active repos in {REPOS_CONFIG_KEY}")
        except BaseException as exc:
            safe_error = _safe_startup_error(exc)
            _report_startup_failure(cw, NAMESPACE, safe_error)
            if safe_error is not exc:
                raise safe_error from None
            raise
        storage = Storage(cfg.s3_bucket, s3)
        now = dt.datetime.now(dt.timezone.utc)
        recorder = recorder_from_env(s3, cfg.s3_bucket, "backfill" if cfg.full_backfill else "collect", cfg.repos, now)
        recorder.start()
        try:
            lock_etag = acquire_collector_lock(s3, cfg.s3_bucket, recorder.run_id, now)
        except BaseException as exc:
            safe_error = _safe_startup_error(exc)
            recorder.finish(
                "failed",
                counts={},
                input_tokens=0,
                output_tokens=0,
                est_cost_usd=0.0,
                cost_basis=COST_BASIS,
                error=safe_error,
            )
            _report_startup_failure(cw, NAMESPACE, safe_error)
            if safe_error is not exc:
                raise safe_error from None
            raise
        if lock_etag is None:
            log.warning("collector_locked run_id=%s", recorder.run_id)
            metrics.emit(cw, NAMESPACE, "CollectorSkippedLocked", 1.0)
            recorder.finish(
                "skipped_locked", counts={}, input_tokens=0, output_tokens=0, est_cost_usd=0.0, cost_basis=COST_BASIS
            )
            print(json.dumps({"skipped": "locked"}))
            if os.getenv("COLLECTOR_STRICT_EXIT") == "1":
                raise SystemExit(20)
            return
        try:
            try:
                job = Ingestion.load(spend_state.store, cfg.kb_id, cfg.kb_data_source_id, cfg.repos, collecting=True)
                job.settle(spend_state)
                seeded_tokens = spend_state.read_pending_tokens()
                guard = SpendGuard(cfg.spend_limit_usd, initial_tokens=seeded_tokens)
                summary = run(cfg, gh, storage, guard, cw, agent, redact, now_iso, spend_state=spend_state)
            except BaseException as exc:
                recorder.finish(
                    "failed",
                    counts={},
                    input_tokens=guard.tokens - seeded_tokens,
                    output_tokens=0,
                    est_cost_usd=_run_cost(guard, seeded_tokens),
                    cost_basis=COST_BASIS,
                    error=exc,
                )
                raise
            status = "spend_halted" if summary.get("halted") else "failed" if summary["run_failed"] else "succeeded"
            recorder.finish(
                status,
                counts={
                    k: summary.get(k) for k in ("collected", "diff_unavailable", "repos_failed", "ingestion_job_id")
                },
                input_tokens=guard.tokens - seeded_tokens,
                output_tokens=0,
                est_cost_usd=_run_cost(guard, seeded_tokens),
                cost_basis=COST_BASIS,
            )
            # The portal owns its repo list in SQLite. Only legacy backfills activate S3 entries.
            if cfg.full_backfill and status == "succeeded" and os.getenv("COLLECTOR_PORTAL_JOB") != "1":
                for full_name in cfg.repos:
                    org, repo = full_name.split("/", 1)
                    try:
                        if not set_repo_state(s3, cfg.s3_bucket, org, repo, "active", now_iso):
                            log.warning("backfill_repo_not_in_list repo=%s", full_name)
                    except Exception as exc:
                        log.error("repo_activation_failed repo=%s error=%s", full_name, type(exc).__name__)
        finally:
            release_collector_lock(s3, cfg.s3_bucket, lock_etag)
    print(json.dumps(summary))
    log.info("run_summary %s", json.dumps(summary, sort_keys=True))
    if status == "spend_halted" and os.getenv("COLLECTOR_STRICT_EXIT") == "1":
        raise SystemExit(21)
    if summary["run_failed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
