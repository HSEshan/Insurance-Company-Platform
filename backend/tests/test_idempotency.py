"""HTTP tests with the quote route harness and in-memory reservations."""

import uuid
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, Mock

import pytest

from app.api import idempotency
from app.core.database import get_db
from app.core.exceptions import ForbiddenError
from app.core.redis_client import get_redis
from app.main import app
from app.models.customer import Customer
from app.models.enums import UserRole
from app.models.idempotency import IdempotencyKey
from app.schemas.payment import PaymentRead
from app.services import claim_service, payment_service, quote_service
from app.workers import tasks
from tests import test_quote_routes
from tests.test_claim_access import make_claim
from tests.test_quote_routes import AUTO, PREFIX, TODAY

h = test_quote_routes.h
client = test_quote_routes.client

HEADERS = {"Idempotency-Key": "test_-12"}
BODY = {
    "policy_type": "auto",
    "effective_date": TODAY.isoformat(),
    "auto_rating": AUTO,
    "auto_details": {"vin": "1HGCM82633A004352"},
}


@pytest.fixture(autouse=True)
def reservations(h, monkeypatch):
    async def insert(db, row):
        if any(
            (r.user_id, r.operation, r.key) == (row.user_id, row.operation, row.key)
            for r in db.rows(IdempotencyKey)
        ):
            return False
        db.add(row)
        return True

    async def session():
        before = h.db.rows(IdempotencyKey)
        commits = h.db.commits
        try:
            yield h.db
        finally:
            if h.db.commits == commits:
                h.db.tables[IdempotencyKey.__table__] = before

    def unavailable():
        pytest.fail("Submission protection requested Redis")

    monkeypatch.setattr(idempotency, "_insert", insert)
    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_redis] = unavailable
    user = h.as_(UserRole.customer)
    h.db.add(Customer(id=uuid.uuid4(), user_id=user.id, date_of_birth=date(1990, 1, 1)))


def check_replay(client, path, body):
    first = client.post(path, headers=HEADERS, json=body)
    assert first.status_code == 201, first.text
    assert "Idempotency-Replayed" not in first.headers
    retry = client.post(path, headers=HEADERS, json=dict(reversed(body.items())))
    assert retry.status_code == 201 and retry.json() == first.json(), retry.text
    assert retry.headers["Idempotency-Replayed"] == "true"
    return first.json()["data"]["id"]


def test_quote(client, h, monkeypatch):
    row_id = check_replay(client, PREFIX, BODY)
    (saved,) = h.db.rows(IdempotencyKey)
    assert saved.user_id == h.user.id and saved.operation == f"POST {PREFIX}"
    assert len(saved.body_digest) == 64 and str(saved.created_id) == row_id
    changed = {**BODY, "auto_rating": {**AUTO, "driver_age": 41}}
    res = client.post(PREFIX, headers=HEADERS, json=changed)
    assert res.status_code == 422 and res.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    denied = AsyncMock(side_effect=ForbiddenError("Access revoked"))
    monkeypatch.setattr(quote_service, "assert_quote_access", denied)
    assert client.post(PREFIX, headers=HEADERS, json=BODY).status_code == 403
    assert len(h.db.rows(IdempotencyKey)) == 1


def test_payment_and_claim_share_key(client, h, monkeypatch):
    h.as_(UserRole.agent)
    payment = PaymentRead(
        id=uuid.uuid4(),
        customer_id=uuid.uuid4(),
        payment_type="premium",
        amount=5,
        currency="USD",
        status="completed",
        created_at=datetime.now(UTC),
    )

    async def record_payment(db, actor, payload, *, created_id):
        payment.id = created_id
        await db.commit()
        return payment

    record = AsyncMock(side_effect=record_payment)
    read = AsyncMock(return_value=payment)
    monkeypatch.setattr(payment_service, "record_premium_payment", record)
    monkeypatch.setattr(payment_service, "get_payment_read", read)
    base = PREFIX.removesuffix("/quotes")
    body = {"amount": 5, "schedule_id": str(uuid.uuid4()), "method": "ach"}
    check_replay(client, base + "/payments", body)
    record.assert_awaited_once()
    assert read.await_count == 2

    claim = make_claim()

    async def submit_claim(db, actor, payload, *, created_id):
        claim.id = created_id
        await db.commit()
        return claim

    submit = AsyncMock(side_effect=submit_claim)
    enqueue = Mock()
    monkeypatch.setattr(tasks, "enqueue", enqueue)
    monkeypatch.setattr(claim_service, "submit_claim", submit)
    monkeypatch.setattr(claim_service, "list_notes", AsyncMock(return_value=[]))
    lookup = AsyncMock(return_value=claim)
    monkeypatch.setattr(claim_service, "get_claim_for", lookup)
    check_replay(
        client,
        base + "/claims",
        {
            "policy_id": str(claim.policy_id),
            "claim_type": "auto_collision",
            "incident_date": TODAY.isoformat(),
            "description": claim.description,
        },
    )
    lookup.assert_awaited_once_with(h.db, claim.id, h.user)
    submit.assert_awaited_once()
    enqueue.assert_called_once()


@pytest.mark.parametrize("key", ["", "short12", "a" * 129, "bad key!", "abc.defg"])
def test_invalid_key(client, h, key):
    assert client.post(PREFIX, headers={"Idempotency-Key": key}, json=BODY).status_code == 422
    assert not h.db.rows(IdempotencyKey)


def test_optional_and_preview(client, h):
    for _ in range(2):
        assert client.post(PREFIX, json=BODY).status_code == 201
        assert (
            client.post(PREFIX + "/rate/auto", headers=HEADERS, json=AUTO).status_code == 200
        )
    assert not h.db.rows(IdempotencyKey)
    headers = {"Idempotency-Key": "a" * 128}
    assert client.post(PREFIX, headers=headers, json=BODY).status_code == 201


def test_same_key_for_another_customer(client, h):
    first = check_replay(client, PREFIX, BODY)
    user = h.as_(UserRole.customer)
    h.db.add(Customer(id=uuid.uuid4(), user_id=user.id, date_of_birth=date(1990, 1, 1)))
    assert check_replay(client, PREFIX, BODY) != first
    assert len(h.db.rows(IdempotencyKey)) == 2


def test_service_failure_releases_key(client, h, monkeypatch):
    with monkeypatch.context() as patch:
        refused = AsyncMock(side_effect=ForbiddenError("Refused"))
        patch.setattr(quote_service, "create_quote", refused)
        assert client.post(PREFIX, headers=HEADERS, json=BODY).status_code == 403
    assert not h.db.rows(IdempotencyKey)
    check_replay(client, PREFIX, BODY)


def test_failed_then_corrected(client, h):
    assert (
        client.post(PREFIX, headers=HEADERS, json={"policy_type": "auto"}).status_code == 422
    )
    assert not h.db.rows(IdempotencyKey)
    check_replay(client, PREFIX, BODY)


def test_key_survives_response_failure(client, h, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(quote_service, "to_read", Mock(side_effect=ForbiddenError("Lost")))
        assert client.post(PREFIX, headers=HEADERS, json=BODY).status_code == 403
    (saved,) = h.db.rows(IdempotencyKey)
    retry = client.post(PREFIX, headers=HEADERS, json=BODY)
    assert retry.headers["Idempotency-Replayed"] == "true"
    assert retry.json()["data"]["id"] == str(saved.created_id)
