"""Checked extraction answers, saved so an interrupted or repeated run does not pay for the same batch again."""

import hashlib
import json
import logging
import os

from .rules_store import prefix

log = logging.getLogger("rules_miner")

# Bump when the saved shape or the checks on it change.
FORMAT_VERSION = 1


def _identity() -> list[str]:
    # The same model name behind another provider or endpoint may answer differently.
    provider = os.getenv("AI_PROVIDER", "none")
    return [provider, os.getenv("AI_MODEL", ""), os.getenv(f"{provider.upper()}_BASE_URL", "")]


class AskCache:
    """One repository's saved batches. Keys are digests, so no prompt text or endpoint is stored."""

    def __init__(self, store, repo: str):
        self.store = store
        self.base = prefix(repo) + "asks/"
        self.identity = _identity()
        self.reused = 0

    def _key(self, prompt: str) -> str:
        payload = json.dumps([FORMAT_VERSION, *self.identity, prompt])
        return self.base + hashlib.sha256(payload.encode()).hexdigest() + ".json"

    def load(self, prompt: str):
        """Return the untrusted saved value, or None. The caller checks it like a model answer."""
        try:
            return json.loads(self.store.read(self._key(prompt)) or b"null")
        except Exception:
            # Saving is an economy, never a reason to stop mining.
            log.warning("Could not load mined batch")
            return None

    def save(self, prompt: str, asks: list[dict]) -> None:
        try:
            self.store.write(self._key(prompt), json.dumps(asks).encode(), "application/json")
        except Exception:
            log.warning("Could not save mined batch")
