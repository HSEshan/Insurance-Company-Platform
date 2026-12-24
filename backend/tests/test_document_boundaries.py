"""Regression tests for document storage boundaries."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from minio.error import S3Error

from app.api.v1.endpoints import documents
from app.core import storage
from app.core.exceptions import AppError
from app.models.enums import DocumentOwnerType, DocumentType, UserRole
from app.services import document_service
from tests.memory_db import MemoryDB
from tests.test_claim_access import FakeSession, make_user
from tests.test_document_records import (
    DeletingSession,
    customer_profile,
    make_document,
    payload,
)


def test_fallback_stays_quoted_after_normalization():
    header = storage.content_disposition("a\uff02b\uff0fc\uff3cd.pdf")
    assert header.startswith('attachment; filename="abcd.pdf";')


@pytest.mark.parametrize("helper", [storage.object_exists, storage.object_size])
async def test_stat_does_not_hide_outages(helper, monkeypatch):
    client = Mock()
    client.stat_object.side_effect = S3Error(None, "SlowDown", "busy", "/", "req", "host")
    monkeypatch.setattr(storage, "get_client", lambda: client)
    with pytest.raises(S3Error):
        await helper("customer-documents", "key")


@pytest.mark.parametrize(
    "size, mime, status",
    [(0, "image/jpeg", 422), (42, "text/html", 415), (42, "image/png", 415), (42, None, 503)],
)
async def test_record_checks_storage_metadata(size, mime, status, monkeypatch):
    client = Mock()
    if mime is None:
        client.stat_object.side_effect = S3Error(None, "SlowDown", "busy", "/", "req", "host")
    else:
        client.stat_object.return_value = SimpleNamespace(size=size, content_type=mime)
    monkeypatch.setattr(storage, "get_client", lambda: client)
    customer = customer_profile()
    db = FakeSession(customer)
    with pytest.raises(AppError) as exc:
        await document_service.record_document(
            db, make_user(UserRole.agent), payload(customer)
        )
    assert exc.value.status_code == status
    assert not db.added and not db.commits


@pytest.mark.parametrize(
    "action", [document_service.verify_document, document_service.delete_document]
)
async def test_evidence_changes_lock_before_checking_verification(action, monkeypatch):
    customer = customer_profile()
    doc = make_document(customer)
    db = DeletingSession(doc, customer)
    db.scalar = AsyncMock(wraps=db.scalar)
    monkeypatch.setattr(storage, "remove_object", AsyncMock())
    await action(db, doc.id, make_user(UserRole.agent))
    assert "FOR UPDATE" in str(db.scalar.await_args_list[0].args[0])


async def test_generated_upload_excludes_cleanup_until_commit(monkeypatch):
    db = FakeSession()
    db.execute = AsyncMock(wraps=db.execute)

    async def upload(bucket, key, *args):
        db.execute.assert_awaited_once()
        statement = db.execute.await_args.args[0]
        assert f"{bucket}/{key}" in statement.compile().params.values()
        assert db.commits == 0

    monkeypatch.setattr(storage, "put_object", upload)
    await document_service.store_generated_document(
        db,
        owner_type=DocumentOwnerType.customer,
        owner_id=customer_profile().id,
        document_type=DocumentType.id_document,
        file_name="generated.pdf",
        content=b"pdf",
    )
    assert db.commits == 1


async def test_owner_page_limits_and_stable_order():
    customer = customer_profile()
    docs = [make_document(customer) for _ in range(3)]
    for doc in docs:
        doc.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    db = MemoryDB(customer, *docs)
    result = await documents.list_documents(
        DocumentOwnerType.customer,
        customer.id,
        None,
        make_user(UserRole.agent),
        db,
        page=2,
        per_page=1,
    )
    assert [row.id for row in result["data"]] == [sorted(d.id for d in docs)[1]]
    assert result["meta"].total == 3


async def test_invalid_object_path_is_a_validation_error(monkeypatch):
    client = storage.Minio("localhost:9000", region="us-east-1")
    monkeypatch.setattr(client, "_execute", Mock(side_effect=AssertionError("unexpected I/O")))
    monkeypatch.setattr(storage, "get_client", lambda: client)
    customer = customer_profile()
    body = payload(customer, storage_key=f"customer/{customer.id}/../file.jpg")
    with pytest.raises(AppError) as exc:
        await document_service.record_document(
            FakeSession(customer), make_user(UserRole.agent), body
        )
    assert exc.value.status_code == 422
