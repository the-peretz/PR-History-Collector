from __future__ import annotations
import json

from core.history import archive_keys, archive_prefixes
from core.storage import ObjectStore
from providers.storage.s3 import S3Store
from collector.repo_config import parse_repo
from collector.kb_doc import render_kb_document


class Storage:
    _active_prefix: str | None = None
    _numbers: set[int]

    def __init__(self, bucket: str, s3_client):
        self.store: ObjectStore = S3Store(bucket, s3_client)

    @classmethod
    def from_store(cls, store: ObjectStore) -> Storage:
        storage = cls.__new__(cls)
        storage.store = store
        return storage

    def write_record(self, org, repo, year, number, record) -> None:
        # Render before the first write: a render failure must not leave a record or sidecar without its document.
        # Order otherwise matters: the KB document goes last, so a crash part-way never leaves a KB hit
        # that points at no record, nor an indexable document without its metadata sidecar.
        o, r = org.lower(), repo.lower()
        if parse_repo(f"{o}/{r}") != (o, r):
            raise ValueError("Invalid repository")
        prefix, index = archive_prefixes(f"{o}/{r}")
        if type(year) is not int or not 1000 <= year <= 9999:
            raise ValueError("Invalid PR year")
        if (
            type(number) is not int
            or not 1 <= number < 10**19
            or type(record.get("number")) is not int
            or record["number"] != number
        ):
            raise ValueError("Invalid PR number")
        partition = f"org={o}/repo={r}/year={year}"
        record_key = f"prs/{partition}/{number}.json"
        kb_key = f"kb/{partition}/{number}.md"
        body = render_kb_document(o, r, record).encode("utf-8")
        data = json.dumps(record).encode("utf-8")
        # The collector holds the repository lease from checkpoint read through publication.
        if self._active_prefix != prefix:
            self._numbers = {n for n, _ in archive_keys(self.store, prefix)}
        # A failed PUT may have reached the store. Force a fresh listing on retry.
        self._active_prefix = None
        self.store.write(index + "count.json", b"null", "application/json")
        self.store.write(record_key, data, "application/json")
        self.store.write(f"{index}{number}.json", str(year).encode(), "application/json")
        self._numbers.add(number)
        self.store.write(index + "count.json", str(len(self._numbers)).encode(), "application/json")
        self._active_prefix = prefix
        self.store.write(
            f"{kb_key}.metadata.json",
            json.dumps(
                {
                    "metadataAttributes": {
                        "org": o,
                        "repo": r,
                        "year": int(year),
                        "pr_number": int(number),
                    }
                }
            ).encode("utf-8"),
            "application/json",
        )
        self.store.write(
            kb_key,
            body,
            "text/markdown; charset=utf-8",
        )

    def _ckpt_key(self, org, repo) -> str:
        return f"_checkpoints/{org.lower()}/{repo.lower()}.json"

    def read_checkpoint(self, org, repo) -> dict:
        self._active_prefix = None
        body = self.store.read(self._ckpt_key(org, repo))
        data = {} if body is None else json.loads(body)
        # A backfill and a windowed collection page through the same list, so each has its own cursor.
        keys = ("resume_cursor", "watermark", "resume_since", "backfill_cursor", "covered_since")
        keys += ("backfill_head", "backfill_floor")
        return {key: data.get(key) for key in keys}

    def write_checkpoint(
        self,
        org,
        repo,
        resume_cursor,
        watermark,
        *,
        resume_since=None,
        backfill_cursor=None,
        covered_since=None,
        backfill_head=None,
        backfill_floor=None,
    ) -> None:
        data = {
            "resume_cursor": resume_cursor,
            "watermark": watermark,
            "resume_since": resume_since,
            "backfill_cursor": backfill_cursor,
            "covered_since": covered_since,
            "backfill_head": backfill_head,
            "backfill_floor": backfill_floor,
        }
        self.store.write(self._ckpt_key(org, repo), json.dumps(data).encode("utf-8"), "application/json")
