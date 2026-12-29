import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


@pytest.fixture(scope="session")
def test_private_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode("ascii")


@pytest.fixture(autouse=True)
def isolate_cloud(monkeypatch):
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    for name in (
        "AWS_REGION",
        "STORAGE_PROVIDER",
        "DATA_DIR",
        "INGESTION_PROVIDER",
        "S3_ENDPOINT_URL",
        "SINCE_MONTHS",
        "AWS_PROFILE",
        "AWS_SESSION_TOKEN",
        "REPOS",
        "FULL_BACKFILL",
        "SPEND_LIMIT_USD",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def base_env(monkeypatch, test_private_key):
    env = {
        "GITHUB_APP_ID": "123456",
        "GITHUB_INSTALLATION_ID": "987654",
        "GITHUB_PRIVATE_KEY_PEM": test_private_key,
        "REPOS": "acme/web,acme/api",
        "S3_BUCKET": "pr-lake",
        "KB_ID": "kb-123",
        "KB_DATA_SOURCE_ID": "ds-123",
        "SNS_TOPIC_ARN": "arn:aws:sns:us-east-1:123456789012:pr-alerts",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return env


class _Body:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data


class RecordingS3:
    """In-memory S3 stand-in: records put_object calls and serves get_object from `objects`."""

    class exceptions:
        class NoSuchKey(Exception):
            def __init__(self, key):
                super().__init__(key)
                self.response = {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}

    class Precondition(Exception):
        def __init__(self):
            super().__init__("PreconditionFailed")
            self.response = {"Error": {"Code": "PreconditionFailed"}, "ResponseMetadata": {"HTTPStatusCode": 412}}

    def __init__(self):
        self.puts = []
        self.deletes = []
        self.objects = {}
        self.etags = {}
        self._n = 0

    def _check(self, Key, IfMatch, IfNoneMatch):
        if IfNoneMatch == "*" and Key in self.objects:
            raise self.Precondition()
        if IfMatch is not None and self.etags.get(Key, '"e0"') != IfMatch:
            raise self.Precondition()

    def put_object(self, IfMatch=None, IfNoneMatch=None, **kwargs):
        self._check(kwargs["Key"], IfMatch, IfNoneMatch)
        self.puts.append(kwargs)
        self.objects[kwargs["Key"]] = kwargs["Body"]
        self._n += 1
        self.etags[kwargs["Key"]] = f'"e{self._n}"'
        return {"ETag": self.etags[kwargs["Key"]]}

    def get_paginator(self, operation):
        assert operation == "list_objects_v2"
        return self

    def paginate(self, Bucket, Prefix):
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        for start in range(0, len(keys), 1000):
            yield {"Contents": [{"Key": key} for key in keys[start : start + 1000]]}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self.exceptions.NoSuchKey(Key)
        return {"Body": _Body(self.objects[Key]), "ETag": self.etags.get(Key, '"e0"')}

    def delete_object(self, Bucket, Key, IfMatch=None):
        self._check(Key, IfMatch, None)
        self.deletes.append(Key)
        self.objects.pop(Key, None)
        self.etags.pop(Key, None)


@pytest.fixture
def s3():
    return RecordingS3()
