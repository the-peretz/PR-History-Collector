import json
import os
import re
from collections.abc import Iterable, Iterator

from collector.repo_config import parse_repo
from core.storage import ObjectStore
from providers.storage import StorageConfig, make_store


def _canonical(repo: str) -> str:
    if not isinstance(repo, str) or repo.count("/") != 1 or not repo.isascii():
        raise ValueError("Expected owner/name")
    try:
        return "/".join(parse_repo(repo))
    except ValueError:
        raise ValueError("Expected owner/name") from None


def archive_prefixes(repo: str) -> tuple[str, str]:
    owner, name = repo.split("/")
    partition = f"org={owner}/repo={name}/"
    return "prs/" + partition, "_index/archive/" + partition


def archive_keys(store: ObjectStore, prefix: str) -> Iterator[tuple[int, str]]:
    pattern = re.compile(re.escape(prefix) + r"year=[0-9]{4}/([1-9][0-9]{0,18})\.json")
    for key in store.iter_keys(prefix):
        if match := pattern.fullmatch(key):
            yield int(match[1]), key


class History:
    def __init__(self, store: ObjectStore, repos: Iterable[str]):
        self.store = store
        self.repos = tuple(dict.fromkeys(_canonical(repo) for repo in repos))
        if not self.repos:
            raise ValueError("REPOS must list at least one repository")

    @classmethod
    def from_env(cls) -> "History":
        repos = [entry for entry in os.environ.get("REPOS", "").split(",") if entry.strip()]
        if not repos:
            raise ValueError("REPOS is required")
        return cls(make_store(StorageConfig.from_env()), repos)

    def require(self, repo: str) -> str:
        canonical = _canonical(repo)
        if canonical not in self.repos:
            raise ValueError("Repository outside REPOS")
        return canonical

    def _read_record(self, key: str, number: int) -> dict | None:
        data = self.store.read(key)
        if data is None:
            return None
        record = json.loads(data)
        if not isinstance(record, dict) or type(record.get("number")) is not int or record["number"] != number:
            raise ValueError("Record does not match its key")
        return record

    def records(self, repo: str) -> Iterator[dict]:
        prefix, _ = archive_prefixes(self.require(repo))
        # Number order, not key or listing order, keeps mining batches stable as new PRs arrive.
        for number, key in sorted(archive_keys(self.store, prefix)):
            if (record := self._read_record(key, number)) is not None:
                yield record

    def count(self, repo: str) -> int:
        prefix, index = archive_prefixes(self.require(repo))
        cached = self.store.read(index + "count.json")
        if isinstance(cached, bytes) and re.fullmatch(rb"0|[1-9][0-9]{0,18}", cached):
            return int(cached)
        return len({number for number, _ in archive_keys(self.store, prefix)})

    def records_by_number(self, repo: str, numbers: Iterable[int]) -> Iterator[dict]:
        """Resolve in request order. Share a single fallback listing across misses."""
        requested = list(numbers)
        if any(type(n) is not int or not 1 <= n < 10**19 for n in requested):
            raise ValueError("Invalid PR number")
        candidates: dict[int, list[str]] | None = None
        for number in requested:
            prefix, index = archive_prefixes(self.require(repo))
            year = self.store.read(f"{index}{number}.json")
            if isinstance(year, bytes) and re.fullmatch(rb"[1-9][0-9]{3}", year):
                key = f"{prefix}year={int(year)}/{number}.json"
                if (record := self._read_record(key, number)) is not None:
                    yield record
                    continue
            if candidates is None:
                candidates = {n: [] for n in requested}
                for n, key in archive_keys(self.store, prefix):
                    if n in candidates:
                        candidates[n].append(key)
            for key in candidates[number]:
                if (record := self._read_record(key, number)) is not None:
                    yield record
                    break

    def record(self, repo: str, number: int) -> dict | None:
        return next(self.records_by_number(repo, [number]), None)
