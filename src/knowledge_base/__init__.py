import math
import os
from threading import Lock

from collector.redact import redact
from core.history import History
from providers.storage import StorageConfig, aws_client
from .postgres import Index


MAX_QUERY_CHARS = 4096
# Retrieve ranks chunks and allows at most 100 per call. Ask for all of them so one long PR cannot fill the result.
BEDROCK_RESULTS = 100


def provider():
    name = os.getenv("VECTOR_PROVIDER", "none")
    if name == "none":
        raise RuntimeError("Semantic search disabled (VECTOR_PROVIDER=none)")
    if name not in ("bedrock", "pgvector"):
        raise ValueError("Unsupported VECTOR_PROVIDER")
    return name


def _integer(value):
    # Bedrock metadata numbers can be represented as doubles.
    if type(value) is float and value.is_integer() and abs(value) < 2**53:
        return int(value)
    if type(value) is not int:
        raise ValueError("Invalid metadata number")
    return value


def _source_uri(raw: str) -> str:
    # Bedrock may percent-encode the partition delimiters in collector keys.
    return raw.replace("%3D", "=").replace("%3d", "=")


class _Bedrock:
    def __init__(self):
        cfg = StorageConfig.from_env()
        if (
            os.getenv("STORAGE_PROVIDER") != "s3"
            or os.getenv("INGESTION_PROVIDER") != "bedrock"
            or not os.getenv("KB_ID", "").strip()
            or not os.getenv("KB_DATA_SOURCE_ID", "").strip()
        ):
            raise ValueError("Bedrock requires managed S3 ingestion")
        self.bucket = cfg.s3_bucket
        self.kb = os.environ["KB_ID"].strip()
        self.source = os.environ["KB_DATA_SOURCE_ID"].strip()
        self.client = aws_client("bedrock-agent-runtime", cfg.aws_region)

    def lookup(self, repo, query, limit):
        org, name = repo.split("/")
        filters = [{"equals": {"key": "org", "value": org}}, {"equals": {"key": "repo", "value": name}}]
        result = self.client.retrieve(
            knowledgeBaseId=self.kb,
            retrievalQuery={"text": query},
            retrievalConfiguration={
                "vectorSearchConfiguration": {"numberOfResults": BEDROCK_RESULTS, "filter": {"andAll": filters}}
            },
        )
        best = {}
        for hit in result["retrievalResults"][:BEDROCK_RESULTS]:
            meta = hit["metadata"]
            number = _integer(meta["pr_number"])
            year = _integer(meta["year"])
            uri = f"s3://{self.bucket}/kb/org={org}/repo={name}/year={year}/{number}.md"
            location = hit["location"]
            if (
                meta["org"] != org
                or meta["repo"] != name
                or not 1000 <= year <= 9999
                or location["type"] != "S3"
                or _source_uri(location["s3Location"]["uri"]) != uri
                or _source_uri(meta.get("x-amz-bedrock-kb-source-uri", uri)) != uri
                or meta.get("x-amz-bedrock-kb-data-source-id", self.source) != self.source
            ):
                raise ValueError("Invalid Bedrock provenance")
            row = (repo, number, hit["content"]["text"], hit["score"])
            if number not in best or row[3] > best[number][3]:
                best[number] = row
        yield from sorted(best.values(), key=lambda row: -row[3])[:limit]


def search_from_env(history: History):
    """Create a lazy search callable with one adapter and budget per server."""
    adapter = None
    lock = Lock()

    def lookup(repo: str, query: str, top_k: int = 5) -> list[dict]:
        nonlocal adapter
        repo = history.require(repo)
        if (
            not isinstance(query, str)
            or not query.strip()
            or len(query) > MAX_QUERY_CHARS
            or type(top_k) is not int
            or not 1 <= top_k <= 20
        ):
            raise ValueError("Expected 1–4096 query characters and top_k between 1 and 20")
        query = redact(query)[0][:MAX_QUERY_CHARS]
        selected = provider()
        with lock:
            try:
                if adapter is None:
                    adapter = Index() if selected == "pgvector" else _Bedrock()
                hits = []
                for actual, number, text, score in adapter.lookup(repo, query, top_k):
                    if (
                        actual != repo
                        or type(number) is not int
                        or not 1 <= number < 2**63
                        or not isinstance(text, str)
                        or not text.strip()
                        or type(score) not in (int, float)
                        or not math.isfinite(score)
                    ):
                        raise ValueError("Invalid retrieval result")
                    hits.append(dict(repo=repo, pr_number=number, text=redact(text)[0][:4096], score=score))
                    if len(hits) == top_k:
                        break
                return hits
            except Exception:
                pass
        raise RuntimeError("Semantic search failed or returned invalid data")

    return lookup


def search(history: History, repo: str, query: str, top_k: int = 5) -> list[dict]:
    return search_from_env(history)(repo, query, top_k)
