"""``core/storage``: MinIO clients, presigned URLs and the server-side helpers.

Presigned URLs are signed by the real ``minio`` SDK (signing is local once the
region is pinned, so no server is needed). The helpers that talk to MinIO are
exercised against a fake client that records calls.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from minio.deleteobjects import DeleteError
from minio.error import S3Error

from app.core import storage
from app.core.config import settings


@pytest.fixture
def fresh_clients() -> Iterator[None]:
    """Rebuild the cached clients from the (patched) settings, then reset them."""
    storage.get_client.cache_clear()
    storage.get_presign_client.cache_clear()
    yield
    storage.get_client.cache_clear()
    storage.get_presign_client.cache_clear()


class FakeMinio:
    def __init__(self, *, buckets: set[str] | None = None) -> None:
        self.buckets = set(buckets or ())
        self.calls: list[tuple[str, tuple, dict]] = []
        self.objects: list[Any] = []
        self.stat_error: Exception | None = None
        self.exists_error: Exception | None = None
        self.delete_errors: list[DeleteError] = []
        self.deleted: list[str] = []

    def bucket_exists(self, bucket: str) -> bool:
        self.calls.append(("bucket_exists", (bucket,), {}))
        if self.exists_error is not None:
            raise self.exists_error
        return bucket in self.buckets

    def make_bucket(self, bucket: str) -> None:
        self.calls.append(("make_bucket", (bucket,), {}))
        self.buckets.add(bucket)

    def put_object(self, bucket, key, data, length, content_type) -> None:
        self.calls.append(
            ("put_object", (bucket, key, data.read()), {"length": length, "ct": content_type})
        )

    def list_objects(self, bucket, prefix="", recursive=False):
        options = {"prefix": prefix, "recursive": recursive}
        self.calls.append(("list_objects", (bucket,), options))
        return iter(self.objects)

    def remove_object(self, bucket, key) -> None:
        self.calls.append(("remove_object", (bucket, key), {}))

    def remove_objects(self, bucket, delete_list):
        # Like the SDK: nothing happens until the generator is consumed.
        def _gen():
            for item in delete_list:
                self.deleted.append(item.name)
            yield from self.delete_errors

        return _gen()

    def stat_object(self, bucket, key):
        self.calls.append(("stat_object", (bucket, key), {}))
        if self.stat_error is not None:
            raise self.stat_error
        return SimpleNamespace(size=2048)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeMinio:
    client = FakeMinio()
    monkeypatch.setattr(storage, "get_client", lambda: client)
    return client


def _s3_error(code: str = "NoSuchKey") -> S3Error:
    return S3Error(None, code, "missing", "/bucket/key", "req", "host")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Clients and presigned URLs                                                   #
# --------------------------------------------------------------------------- #
def test_bucket_names_match_the_spec() -> None:
    assert [b.value for b in storage.Bucket] == [
        "policy-documents",
        "claim-documents",
        "customer-documents",
        "temp-uploads",
    ]


def test_presign_client_signs_for_the_public_endpoint_over_https(
    monkeypatch: pytest.MonkeyPatch, fresh_clients
) -> None:
    monkeypatch.setattr(settings, "MINIO_ENDPOINT", "minio:9000")
    monkeypatch.setattr(settings, "MINIO_PUBLIC_ENDPOINT", "files.example.com")
    monkeypatch.setattr(settings, "MINIO_USE_SSL", True)
    monkeypatch.setattr(settings, "MINIO_REGION", "us-west-2")
    monkeypatch.setattr(settings, "PRESIGNED_URL_EXPIRY_MINUTES", 7)

    url = storage.presigned_put_url("temp-uploads", "u/1/file.pdf")

    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == (
        "https",
        "files.example.com",
        "/temp-uploads/u/1/file.pdf",
    )
    query = parse_qs(parts.query)
    assert query["X-Amz-Expires"] == ["420"]
    assert "/us-west-2/s3/aws4_request" in query["X-Amz-Credential"][0]
    assert storage.get_presign_client() is storage.get_presign_client()


def test_server_client_is_always_plain_http_on_the_internal_endpoint(
    monkeypatch: pytest.MonkeyPatch, fresh_clients
) -> None:
    monkeypatch.setattr(settings, "MINIO_ENDPOINT", "minio:9000")
    monkeypatch.setattr(settings, "MINIO_USE_SSL", True)

    client = storage.get_client()
    url = client.presigned_get_object("claim-documents", "k")

    assert url.startswith("http://minio:9000/claim-documents/k?")
    assert storage.get_client() is client


def test_presigned_get_forces_a_download_with_the_original_name(
    monkeypatch: pytest.MonkeyPatch, fresh_clients
) -> None:
    monkeypatch.setattr(settings, "MINIO_PUBLIC_ENDPOINT", "localhost:9000")
    monkeypatch.setattr(settings, "MINIO_USE_SSL", False)

    url = storage.presigned_get_url("policy-documents", "p/1/abc", file_name="résumé.pdf")

    parts = urlsplit(url)
    assert parts.scheme == "http" and parts.netloc == "localhost:9000"
    query = parse_qs(parts.query)
    assert query["response-content-disposition"] == [
        storage.content_disposition("résumé.pdf")
    ]


def test_presigned_get_without_a_name_adds_no_disposition(fresh_clients) -> None:
    url = storage.presigned_get_url("policy-documents", "p/1/abc")
    assert "response-content-disposition" not in parse_qs(urlsplit(url).query)



def test_disposition_for_a_name_with_no_ascii_at_all() -> None:
    # Nothing survives the ASCII fold, so the plain filename falls back while
    # filename* still carries the real name.
    assert storage.content_disposition("保険") == (
        "attachment; filename=\"download\"; filename*=UTF-8''%E4%BF%9D%E9%99%BA"
    )

# --------------------------------------------------------------------------- #
# Server-side helpers                                                          #
# --------------------------------------------------------------------------- #
async def test_ensure_buckets_creates_only_the_missing_ones(fake: FakeMinio) -> None:
    fake.buckets = {"policy-documents", "temp-uploads"}

    await storage.ensure_buckets()

    made = [args[0] for name, args, _ in fake.calls if name == "make_bucket"]
    assert made == ["claim-documents", "customer-documents"]
    assert fake.buckets == {b.value for b in storage.Bucket}

    fake.calls.clear()
    await storage.ensure_buckets()  # idempotent
    assert not [c for c in fake.calls if c[0] == "make_bucket"]


async def test_put_object_uploads_the_bytes_with_length_and_type(fake: FakeMinio) -> None:
    await storage.put_object(
        "policy-documents", "p/1/decl.pdf", b"%PDF-1.4", "application/pdf"
    )

    assert fake.calls == [
        (
            "put_object",
            ("policy-documents", "p/1/decl.pdf", b"%PDF-1.4"),
            {"length": 8, "ct": "application/pdf"},
        )
    ]


async def test_list_objects_is_recursive_and_skips_nameless_entries(fake: FakeMinio) -> None:
    stamp = datetime(2026, 12, 1, tzinfo=UTC)
    fake.objects = [
        SimpleNamespace(object_name="a/1.pdf", last_modified=stamp, size=10),
        SimpleNamespace(object_name="a/2.pdf", last_modified=None, size=None),
        SimpleNamespace(object_name=None, last_modified=stamp, size=5),
    ]

    listed = await storage.list_objects("temp-uploads", prefix="a/")

    assert listed == [
        storage.StoredObject(key="a/1.pdf", last_modified=stamp, size=10),
        storage.StoredObject(key="a/2.pdf", last_modified=None, size=0),
    ]
    assert fake.calls == [
        ("list_objects", ("temp-uploads",), {"prefix": "a/", "recursive": True})
    ]


async def test_remove_object_deletes_one_key(fake: FakeMinio) -> None:
    await storage.remove_object("claim-documents", "c/1/x.png")
    assert fake.calls == [("remove_object", ("claim-documents", "c/1/x.png"), {})]


async def test_remove_objects_consumes_the_lazy_delete(fake: FakeMinio) -> None:
    await storage.remove_objects("temp-uploads", ["k1", "k2"])
    assert fake.deleted == ["k1", "k2"]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Bug: remove_objects discards the per-object DeleteError results MinIO "
        "returns, so the storage sweep counts and logs failed deletes as removed."
    ),
)
async def test_remove_objects_surfaces_per_object_failures(fake: FakeMinio) -> None:
    fake.delete_errors = [
        DeleteError(code="AccessDenied", message="denied", name="k2", version_id=None)
    ]
    try:
        result: Any = await storage.remove_objects("temp-uploads", ["k1", "k2"])
    except Exception:
        return  # surfaced as an error: fine
    # ...or reported back to the caller.
    assert result == ["k2"]


async def test_object_exists_and_size_when_present(fake: FakeMinio) -> None:
    assert await storage.object_exists("temp-uploads", "k") is True
    assert await storage.object_size("temp-uploads", "k") == 2048


async def test_object_exists_and_size_when_missing(fake: FakeMinio) -> None:
    fake.stat_error = _s3_error()
    assert await storage.object_exists("temp-uploads", "k") is False
    assert await storage.object_size("temp-uploads", "k") is None


async def test_stat_helpers_let_connection_errors_propagate(fake: FakeMinio) -> None:
    # Only "the object isn't there" is an answer; an outage must not look like
    # a missing upload.
    fake.stat_error = ConnectionError("minio down")
    with pytest.raises(ConnectionError):
        await storage.object_exists("temp-uploads", "k")
    with pytest.raises(ConnectionError):
        await storage.object_size("temp-uploads", "k")


async def test_check_connection_reports_reachability(fake: FakeMinio) -> None:
    assert await storage.check_connection() is True
    assert fake.calls == [("bucket_exists", ("temp-uploads",), {})]

    fake.exists_error = ConnectionError("minio down")
    assert await storage.check_connection() is False

