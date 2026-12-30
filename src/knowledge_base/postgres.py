import hashlib
import json
import math
import os
from struct import pack, unpack

from collector.kb_doc import render_kb_document
from collector.redact import redact
from providers import ai

CHUNK = 2000


def connect():
    import psycopg

    return psycopg.connect(
        os.environ["PGVECTOR_DSN"], autocommit=True, connect_timeout=5, options="-c statement_timeout=30000"
    )


class Index:
    def __init__(self):
        if not os.getenv("PGVECTOR_DSN", "").strip():
            raise ValueError("PGVECTOR_DSN required")
        self.dimensions = int(os.environ["EMBEDDING_DIMENSIONS"])
        if not 1 <= self.dimensions <= 16000:
            raise ValueError("Invalid embedding dimensions")
        self.embedder = ai.embedder_from_env()
        if self.embedder is None:
            raise ValueError("Embedding provider disabled")
        provider = os.environ["EMBEDDING_PROVIDER"]
        endpoint = (
            os.getenv("AWS_REGION", "us-east-1") if provider == "bedrock" else os.getenv(provider.upper() + "_BASE_URL")
        )
        # Store a fingerprint only, since private endpoint paths may be sensitive.
        config = [provider, os.environ["EMBEDDING_MODEL"].strip(), endpoint, self.dimensions]
        self.identity = hashlib.sha256(json.dumps(config).encode()).hexdigest()

    def initialize(self):
        with connect() as db, db.transaction():
            db.execute("CREATE EXTENSION IF NOT EXISTS vector")
            db.execute("""CREATE TABLE IF NOT EXISTS pr_embedding (
                singleton boolean PRIMARY KEY CHECK (singleton), identity_hash text NOT NULL)""")
            db.execute("INSERT INTO pr_embedding VALUES (true, %s) ON CONFLICT DO NOTHING", (self.identity,))
            self.check(db)
            db.execute("""CREATE TABLE IF NOT EXISTS pr_chunks (
                repo text NOT NULL, pr_number bigint NOT NULL CHECK (pr_number > 0),
                part integer NOT NULL, digest text NOT NULL, body text NOT NULL, embedding vector NOT NULL,
                PRIMARY KEY (repo, pr_number, part))""")

    def check(self, db):
        if db.execute("SELECT identity_hash FROM pr_embedding WHERE singleton").fetchone() != (self.identity,):
            raise RuntimeError("Index embedding configuration mismatch")

    def vector(self, text):
        values = self.embedder.embed(text)
        if (
            not isinstance(values, list)
            or len(values) != self.dimensions
            or not all(type(value) in (int, float) and abs(value) <= 3.4028234663852886e38 for value in values)
        ):
            raise ValueError("Invalid embedding vector")
        # pgvector stores float32. Check the norm after conversion.
        fmt = f"{self.dimensions}f"
        floats = unpack(fmt, pack(fmt, *values))
        if not math.hypot(*floats):
            raise ValueError("Zero embedding vector")
        return json.dumps(floats)

    def replace(self, repo, record):
        document = redact(render_kb_document(*repo.split("/"), record))[0]
        digest = hashlib.sha256(document.encode()).hexdigest()
        key = (repo, record["number"])
        with connect() as db:
            self.check(db)
            if db.execute("SELECT digest FROM pr_chunks WHERE repo=%s AND pr_number=%s AND part=0", key).fetchone() == (
                digest,
            ):
                return
            # Finish model work before opening a write transaction.
            rows = []
            for offset in range(0, len(document), CHUNK):
                chunk = document[offset : offset + CHUNK]
                if chunk.strip():
                    rows.append((*key, len(rows), digest, chunk, self.vector(chunk)))
            with db.transaction(), db.cursor() as cursor:
                db.execute("DELETE FROM pr_chunks WHERE repo=%s AND pr_number=%s", key)
                cursor.executemany(
                    """INSERT INTO pr_chunks (repo,pr_number,part,digest,body,embedding)
                    VALUES (%s,%s,%s,%s,%s,%s::vector)""",
                    rows,
                )

    def lookup(self, repo, query, limit):
        with connect() as db:
            self.check(db)
            # Keep each PR's best chunk before the limit so one long PR cannot fill the result.
            return db.execute(
                """SELECT repo,pr_number,body,score FROM (
                    SELECT DISTINCT ON (pr_number) repo,pr_number,body,1-(embedding <=> %s::vector) AS score
                    FROM pr_chunks WHERE repo=%s ORDER BY pr_number,score DESC,part
                ) AS best ORDER BY score DESC,pr_number LIMIT %s""",
                (self.vector(query), repo, limit),
            ).fetchall()
