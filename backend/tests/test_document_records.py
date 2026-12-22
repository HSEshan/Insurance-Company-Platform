"""Upload recording, verification and deletion of documents.

``record_document`` is the second half of the presigned-upload flow: it must
only attach an object that sits under the caller's own owner prefix, trust the
object store (not the client) for existence and size, and stay inside the
upload policy. Deletion of verified evidence is manager-only and audited.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest

from app.core import storage
from app.core.config import settings
from app.core.exceptions import AppError, ForbiddenError
from app.models.customer import Customer
from app.models.document import Document
from app.models.enums import DocumentOwnerType, DocumentType, UserRole
from app.schemas.document import DocumentCreate
from app.services import document_service
from tests.test_claim_access import FakeSession, make_user


class FakeStore:
    def __init__(self, sizes: dict[tuple[str, str], int] | None = None) -> None:
        self.sizes = sizes or {}
        self.stat_calls: list[tuple[str, str]] = []
        self.removed: list[tuple[str, str]] = []

    async def object_size(self, bucket: str, key: str) -> int | None:
        self.stat_calls.append((bucket, key))
        return self.sizes.get((bucket, key))

    async def remove_object(self, bucket: str, key: str) -> None:
        self.removed.append((bucket, key))


class DeletingSession(FakeSession):
    def __init__(self, *rows: object) -> None:
        super().__init__(*rows)
        self.deleted: list[object] = []

    async def delete(self, obj: object) -> None:
        self.deleted.append(obj)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake = FakeStore()
    monkeypatch.setattr(storage, "object_size", fake.object_size)
    monkeypatch.setattr(storage, "remove_object", fake.remove_object)
    return fake


BUCKET = document_service.bucket_for(DocumentOwnerType.customer)


def customer_profile(user_id: uuid.UUID | None = None) -> Customer:
    return Customer(id=uuid.uuid4(), user_id=user_id or uuid.uuid4())


def payload(customer: Customer, **overrides) -> DocumentCreate:
    fields = {
        "owner_type": DocumentOwnerType.customer,
        "owner_id": customer.id,
        "document_type": DocumentType.id_document,
        "file_name": "license.jpg",
        "mime_type": "image/jpeg",
        "storage_bucket": BUCKET,
        "storage_key": f"customer/{customer.id}/{uuid.uuid4().hex}.jpg",
        "file_size_bytes": 1024,
    }
    fields.update(overrides)
    return DocumentCreate(**fields)


# --------------------------------------------------------------------------- #
# record_document                                                              #
# --------------------------------------------------------------------------- #
async def test_customer_cannot_attach_to_another_customers_profile(store: FakeStore) -> None:
    me = make_user(UserRole.customer)
    someone_else = customer_profile()
    with pytest.raises(ForbiddenError):
        await document_service.record_document(
            FakeSession(someone_else), me, payload(someone_else)
        )
    assert store.stat_calls == []


async def test_bucket_must_match_owner_type(store: FakeStore) -> None:
    me = make_user(UserRole.customer)
    mine = customer_profile(me.id)
    other_bucket = document_service.bucket_for(DocumentOwnerType.claim)
    with pytest.raises(AppError) as exc:
        await document_service.record_document(
            FakeSession(mine), me, payload(mine, storage_bucket=other_bucket)
        )
    assert exc.value.code == "INVALID_STORAGE_BUCKET"


@pytest.mark.parametrize(
    "key_for",
    [
        lambda mine, other: f"customer/{other}/{uuid.uuid4().hex}.jpg",
        lambda mine, other: f"claim/{mine}/{uuid.uuid4().hex}.jpg",
        lambda mine, other: f"customer/{mine}{uuid.uuid4().hex}.jpg",
        lambda mine, other: f"{uuid.uuid4().hex}.jpg",
    ],
    ids=["other-owner", "other-owner-type", "missing-separator", "unscoped"],
)
async def test_cannot_claim_an_object_outside_own_prefix(store: FakeStore, key_for) -> None:
    """Stops a caller attaching someone else's upload to their own record."""
    me = make_user(UserRole.customer)
    mine = customer_profile(me.id)
    key = key_for(mine.id, uuid.uuid4())
    store.sizes[(BUCKET, key)] = 10
    with pytest.raises(AppError) as exc:
        await document_service.record_document(
            FakeSession(mine), me, payload(mine, storage_key=key)
        )
    assert exc.value.code == "INVALID_STORAGE_KEY"
    assert store.stat_calls == []


async def test_missing_upload_is_refused(store: FakeStore) -> None:
    me = make_user(UserRole.customer)
    mine = customer_profile(me.id)
    db = FakeSession(mine, None)
    with pytest.raises(AppError) as exc:
        await document_service.record_document(db, me, payload(mine))
    assert exc.value.code == "UPLOAD_NOT_FOUND"
    assert db.commits == 0


async def test_oversized_object_is_deleted_even_if_client_lied(store: FakeStore) -> None:
    me = make_user(UserRole.customer)
    mine = customer_profile(me.id)
    body = payload(mine, file_size_bytes=100)
    store.sizes[(BUCKET, body.storage_key)] = settings.max_upload_size_bytes + 1
    db = FakeSession(mine, None)
    with pytest.raises(AppError) as exc:
        await document_service.record_document(db, me, body)
    assert exc.value.code == "FILE_TOO_LARGE"
    assert store.removed == [(BUCKET, body.storage_key)]
    assert db.commits == 0


async def test_recorded_size_comes_from_the_object_store(store: FakeStore) -> None:
    me = make_user(UserRole.customer)
    mine = customer_profile(me.id)
    body = payload(mine, file_size_bytes=1)
    store.sizes[(BUCKET, body.storage_key)] = 4096
    db = FakeSession(mine, None)

    doc = await document_service.record_document(db, me, body)

    assert doc.file_size_bytes == 4096
    assert doc.uploaded_by == me.id
    assert doc.storage_bucket == BUCKET
    assert doc.is_verified in (None, False)
    assert db.commits == 1


@pytest.mark.parametrize("mime_type", ["application/x-msdownload", None])
async def test_record_enforces_the_upload_type_allowlist(
    store: FakeStore, mime_type: str | None
) -> None:
    """Presign checks the allowlist but the presigned PUT does not bind the type,
    so record must re-check it, with the same error as presign."""
    me = make_user(UserRole.customer)
    mine = customer_profile(me.id)
    body = payload(mine, mime_type=mime_type, file_name="invoice.exe")
    store.sizes[(BUCKET, body.storage_key)] = 2048
    db = FakeSession(mine, None)
    with pytest.raises(AppError) as exc:
        await document_service.record_document(db, me, body)
    assert exc.value.code == "UNSUPPORTED_MEDIA_TYPE"
    assert exc.value.status_code == 415
    assert db.commits == 0 and db.added == []


async def test_upload_is_audited(store: FakeStore) -> None:
    """specs.md §6.9 audits documents on upload, verify and delete."""
    me = make_user(UserRole.customer)
    mine = customer_profile(me.id)
    body = payload(mine)
    store.sizes[(BUCKET, body.storage_key)] = 2048
    db = FakeSession(mine, None)
    await document_service.record_document(db, me, body)
    audit = next(o for o in db.added if getattr(o, "action", None) == "document.uploaded")
    assert audit.actor_id == me.id
    assert audit.entity_type == "document"
    assert audit.new_value == {
        "file_name": "license.jpg",
        "mime_type": "image/jpeg",
        "document_type": DocumentType.id_document.value,
        "file_size_bytes": 2048,
        "owner_type": "customer",
        "owner_id": str(mine.id),
    }
    assert db.commits == 1


# --------------------------------------------------------------------------- #
# verify / delete                                                              #
# --------------------------------------------------------------------------- #
def make_document(customer: Customer, *, verified: bool = False) -> Document:
    return Document(
        id=uuid.uuid4(),
        owner_type=DocumentOwnerType.customer,
        owner_id=customer.id,
        document_type=DocumentType.id_document,
        file_name="license.jpg",
        storage_bucket=BUCKET,
        storage_key=f"customer/{customer.id}/abc.jpg",
        is_verified=verified,
    )


async def test_customer_cannot_verify_own_document() -> None:
    me = make_user(UserRole.customer)
    mine = customer_profile(me.id)
    doc = make_document(mine)
    with pytest.raises(ForbiddenError):
        await document_service.verify_document(FakeSession(doc, mine), doc.id, me)
    assert doc.is_verified is False


async def test_agent_verification_is_audited() -> None:
    agent = make_user(UserRole.agent)
    profile = customer_profile()
    doc = make_document(profile)
    db = FakeSession(doc, profile)
    await document_service.verify_document(db, doc.id, agent)
    assert doc.is_verified is True
    assert doc.verified_by == agent.id
    assert "document.verified" in [getattr(o, "action", "") for o in db.added]


@pytest.mark.parametrize("role", [UserRole.customer, UserRole.adjuster])
async def test_only_agents_and_managers_delete(store: FakeStore, role: UserRole) -> None:
    profile = customer_profile()
    doc = make_document(profile)
    db = DeletingSession(doc, profile)
    with pytest.raises(ForbiddenError):
        await document_service.delete_document(db, doc.id, make_user(role))
    assert db.deleted == [] and store.removed == []


async def test_agent_outside_scope_cannot_learn_verification(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = make_document(customer_profile(), verified=True)
    db = DeletingSession(doc)
    denied = ForbiddenError("Outside scope")
    monkeypatch.setattr(document_service, "assert_owner_access", AsyncMock(side_effect=denied))
    with pytest.raises(ForbiddenError) as exc:
        await document_service.delete_document(db, doc.id, make_user(UserRole.agent))
    assert exc.value is denied
    assert db.deleted == [] and store.removed == []


async def test_agent_cannot_delete_verified_evidence(store: FakeStore) -> None:
    profile = customer_profile()
    doc = make_document(profile, verified=True)
    db = DeletingSession(doc, profile)
    with pytest.raises(ForbiddenError):
        await document_service.delete_document(db, doc.id, make_user(UserRole.agent))
    assert db.deleted == [] and store.removed == []


async def test_manager_deletes_verified_document_with_audit_then_object(
    store: FakeStore,
) -> None:
    manager = make_user(UserRole.manager)
    profile = customer_profile()
    doc = make_document(profile, verified=True)
    db = DeletingSession(doc, profile, None)

    await document_service.delete_document(db, doc.id, manager)

    assert db.deleted == [doc]
    assert db.commits == 1
    assert store.removed == [(BUCKET, doc.storage_key)]
    audit = next(o for o in db.added if getattr(o, "action", None) == "document.deleted")
    assert audit.actor_id == manager.id
    assert audit.old_value["is_verified"] is True


async def test_registration_retry_cannot_create_a_second_reference(store: FakeStore) -> None:
    me = make_user(UserRole.customer)
    mine = customer_profile(me.id)
    body = payload(mine)
    store.sizes[(BUCKET, body.storage_key)] = 1
    first = await document_service.record_document(FakeSession(mine, None), me, body)
    retry = FakeSession(mine, first.id)
    with pytest.raises(AppError) as exc:
        await document_service.record_document(retry, me, body)
    assert exc.value.status_code == 409
    assert retry.added == [] and store.removed == []


async def test_delete_preserves_object_still_referenced_after_commit(store: FakeStore) -> None:
    profile = customer_profile()
    doc = make_document(profile)
    db = DeletingSession(doc, profile, uuid.uuid4())
    await document_service.delete_document(db, doc.id, make_user(UserRole.manager))
    assert db.deleted == [doc]
    assert store.removed == []


async def test_empty_put_cannot_bypass_positive_presign_size(store: FakeStore) -> None:
    me = make_user(UserRole.customer)
    mine = customer_profile(me.id)
    body = payload(mine, file_size_bytes=1)
    store.sizes[(BUCKET, body.storage_key)] = 0
    db = FakeSession(mine, None)
    with pytest.raises(AppError) as exc:
        await document_service.record_document(db, me, body)
    assert exc.value.status_code == 422
    assert db.added == []
    assert store.removed == [(BUCKET, body.storage_key)]
