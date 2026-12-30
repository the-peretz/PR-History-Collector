from collections.abc import Iterator, Sequence
from typing import Protocol


class CollectionConfig(Protocol):
    @property
    def repos(self) -> Sequence[str]: ...
    @property
    def full_backfill(self) -> bool: ...
    @property
    def since_months(self) -> int: ...


class PartialDiff(str):
    """A diff with files missing. Returned by get_pull_files_patch so the record can say so."""


class Source(Protocol):
    def iter_pr_pages(self, owner: str, repo: str, cursor: str | None) -> Iterator[dict]: ...
    def get_diff(self, owner: str, repo: str, number: int) -> str: ...
    def get_pull_files_patch(self, owner: str, repo: str, number: int) -> str: ...


class Worker(Protocol):
    def run(self, cfg: CollectionConfig, gh: Source, now_iso: str) -> dict: ...
