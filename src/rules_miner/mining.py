import os
from itertools import batched

from providers import ai
from .clusterer import group_asks, finalize_rules
from .consolidate import consolidate_groups
from .extractor import extract_asks
from .reporting import Counts


def require_model():
    model = ai.generator_from_env(timeout=ai.batch_timeout())
    if model is None:
        raise ValueError("Set AI_PROVIDER to enable mining")
    return model


def mine_records(model, records, *, counts: Counts | None = None, allow_empty=False, cache=None) -> list[dict]:
    counts = counts or Counts()
    size = int(os.getenv("MINER_BATCH_SIZE", "20"))
    support = int(os.getenv("MIN_SUPPORT", "3"))
    consolidate = os.getenv("CONSOLIDATE_RULES", "true").lower()
    if not 1 <= size <= 20 or support < 1 or consolidate not in ("true", "false"):
        raise ValueError("Invalid miner settings")
    asks = []
    for batch in batched(records, size):
        counts.records += len(batch)
        counts.batches += 1
        try:
            asks.extend(extract_asks(model, list(batch), cache))
        except Exception:
            counts.batches_failed += 1
            raise
        if cache:
            counts.batches_reused = cache.reused
    groups = group_asks(asks)
    if consolidate == "true" and len(groups) >= 2:
        try:
            groups = consolidate_groups(model, groups)
        except Exception:
            counts.consolidation = "failed"
            raise
        counts.consolidation = "ok"
    rules = finalize_rules(groups, support)
    counts.rules = len(rules)
    if not rules and not (allow_empty and counts.records):
        raise ValueError("No supported rules")
    return rules
