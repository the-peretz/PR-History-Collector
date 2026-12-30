"""Per-repository counts and provider-reported usage, without prompts or raw errors."""

import json
import logging
import os
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from collector.metrics import emit_many
from collector.run_record import new_run_id, portal_metadata
from core.ai import Generation, Generator
from providers.ai.budget import Budget, BudgetUnavailable
from providers.storage import aws_client

log = logging.getLogger(__name__)


@dataclass
class Counts:
    records: int = 0
    batches: int = 0
    batches_failed: int = 0
    batches_reused: int = 0
    consolidation: str = "skipped"
    rules: int = 0
    written: bool = False


class MeteredModel:
    """Track one repository while the underlying model shares a budget across repositories."""

    def __init__(self, model: Generator):
        self.model = model
        self.inputs = 0
        self.outputs = 0
        self.incomplete = False

    def generate(self, prompt: str, max_tokens: int) -> Generation:
        try:
            result = self.model.generate(prompt, max_tokens)
        except BudgetUnavailable:
            # A rejected reservation sent no request.
            raise
        except BaseException:
            self.incomplete = True
            raise
        self.inputs += result.input_tokens
        self.outputs += result.output_tokens
        return result

    def usage(self) -> dict:
        budget = getattr(self.model, "budget", None)
        estimate = None
        if isinstance(budget, Budget) and not self.incomplete:
            estimate = float((self.inputs * budget.input_rate + self.outputs * budget.output_rate) / 1_000_000)
        return {
            "input_tokens": self.inputs,
            "output_tokens": self.outputs,
            "est_cost_usd": estimate,
            "cost_basis": "generation_estimate" if estimate is not None else None,
        }


class MiningRun:
    def __init__(self, history, repo, model):
        self.store = history.store
        self.repo = repo
        self.model = MeteredModel(model)
        self.counts = Counts()
        self.started = datetime.now(UTC)
        self.run_id = new_run_id("mine", self.started)

    def record(self, status):
        doc = {
            "run_id": self.run_id,
            "kind": "mine",
            "repos": [self.repo],
            "started_at": self.started.isoformat(),
            "ended_at": None if status == "running" else datetime.now(UTC).isoformat(),
            **portal_metadata(),
            "status": status,
            "counts": asdict(self.counts),
            **self.model.usage(),
        }
        try:
            self.store.write(f"_runs/{self.run_id}.json", json.dumps(doc).encode(), "application/json")
        except Exception:
            log.warning("Could not save mining run %s", self.run_id)

        if status != "running":
            _report_metrics(status, self.counts, doc["est_cost_usd"])


def _report_metrics(status, counts, estimate):
    if os.getenv("MINER_METRICS", "").lower() != "true" and os.getenv("INGESTION_PROVIDER") != "bedrock":
        return
    metrics = []
    if estimate:
        metrics.append(("MinerSpendUSD", estimate, "None"))
    if counts.batches_failed:
        metrics.append(("BatchesFailed", counts.batches_failed, "Count"))
    if status == "skipped_locked":
        metrics.append(("MinerSkippedLocked", 1, "Count"))
    if status == "spend_halted":
        metrics.append(("MinerSpendHalt", 1, "Count"))
    if not metrics:
        return
    try:
        cloudwatch = aws_client("cloudwatch", os.getenv("AWS_REGION", "us-east-1"))
        emit_many(cloudwatch, "PRCollector", metrics)
    except Exception:
        log.warning("Could not publish mining metrics")
