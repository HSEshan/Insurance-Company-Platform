"""HTTP tests with the quote route harness and in-memory Redis."""

import uuid
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from redis.exceptions import RedisError

from app.core.exceptions import ForbiddenError
from app.core.redis_client import get_redis
from app.main import app
from app.models.customer import Customer
from app.models.enums import UserRole
from app.schemas.payment import PaymentRead
from app.services import claim_service, payment_service, quote_service
from app.workers import tasks
from tests import test_quote_routes
from tests.test_claim_access import make_claim
from tests.test_mfa import FakeRedis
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


class Redis(FakeRedis):
    async def eval(self, script, count, key, token, result, ttl):
        if await self.get(key) != token:
            return 0
        if result:
            return await self.set(key, result, ex=ttl)
        return await self.delete(key)


@pytest.fixture(autouse=True)
def cache(h):
    redis = Redis()
    app.dependency_overrides[get_redis] = lambda: redis
    user = h.as_(UserRole.customer)
    h.db.add(Customer(id=uuid.uuid4(), user_id=user.id, date_of_birth=date(1990, 1, 1)))
    return redis


def check_replay(client, path, body):
    first = client.post(path, headers=HEADERS, json=body)
    assert first.status_code == 201, first.text
    assert "Idempotency-Replayed" not in first.headers
    retry = client.post(path, headers=HEADERS, json=dict(reversed(body.items())))
    assert retry.status_code == 201 and retry.json() == first.json(), retry.text
    assert retry.headers["Idempotency-Replayed"] == "true"
    return first.json()["data"]["id"]


def test_quote(client, cache, h, monkeypatch):
    row_id = check_replay(client, PREFIX, BODY)
    (key,) = cache.store
    assert f":{h.user.id}:POST:{PREFIX}:" in key
    assert cache.ttls[key] == 86400
    digest, state, value = cache.store[key].split(":")
    assert len(digest) == 64 and state == "done" and value == row_id
    changed = {**BODY, "auto_rating": {**AUTO, "driver_age": 41}}
    res = client.post(PREFIX, headers=HEADERS, json=changed)
    assert res.status_code == 422 and res.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    denied = AsyncMock(side_effect=ForbiddenError("Access revoked"))
    monkeypatch.setattr(quote_service, "assert_quote_access", denied)
    assert client.post(PREFIX, headers=HEADERS, json=BODY).status_code == 403
    assert len(cache.store) == 1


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
    record = AsyncMock(return_value=payment)
    read = AsyncMock(return_value=payment)
    monkeypatch.setattr(payment_service, "record_premium_payment", record)
    monkeypatch.setattr(payment_service, "get_payment_read", read)
    base = PREFIX.removesuffix("/quotes")
    body = {"amount": 5, "schedule_id": str(uuid.uuid4()), "method": "ach"}
    check_replay(client, base + "/payments", body)
    record.assert_awaited_once()
    assert read.await_count == 2

    claim = make_claim()
    submit = AsyncMock(return_value=claim)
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
def test_invalid_key(client, cache, key):
    assert client.post(PREFIX, headers={"Idempotency-Key": key}, json=BODY).status_code == 422
    assert not cache.store


def test_optional_and_preview(client, cache):
    for _ in range(2):
        assert client.post(PREFIX, json=BODY).status_code == 201
        assert (
            client.post(PREFIX + "/rate/auto", headers=HEADERS, json=AUTO).status_code == 200
        )
    assert not cache.store
    headers = {"Idempotency-Key": "a" * 128}
    assert client.post(PREFIX, headers=headers, json=BODY).status_code == 201


def test_same_key_for_another_customer(client, cache, h):
    first = check_replay(client, PREFIX, BODY)
    user = h.as_(UserRole.customer)
    h.db.add(Customer(id=uuid.uuid4(), user_id=user.id, date_of_birth=date(1990, 1, 1)))
    assert check_replay(client, PREFIX, BODY) != first
    assert len(cache.store) == 2


def test_service_failure_releases_key(client, cache, monkeypatch):
    with monkeypatch.context() as patch:
        refused = AsyncMock(side_effect=ForbiddenError("Refused"))
        patch.setattr(quote_service, "create_quote", refused)
        assert client.post(PREFIX, headers=HEADERS, json=BODY).status_code == 403
    assert not cache.store
    check_replay(client, PREFIX, BODY)


def test_failed_then_corrected(client, cache):
    assert (
        client.post(PREFIX, headers=HEADERS, json={"policy_type": "auto"}).status_code == 422
    )
    assert not cache.store
    check_replay(client, PREFIX, BODY)


@pytest.mark.parametrize("fail", [False, True])
def test_overlap_and_expired_owner(client, cache, monkeypatch, fail):
    create = quote_service.create_quote

    async def overlapping(*args):
        (key,) = cache.store
        assert cache.ttls[key] == 60
        res = client.post(PREFIX, headers=HEADERS, json=BODY)
        assert res.status_code == 409
        assert res.json()["error"]["code"] == "IDEMPOTENCY_IN_PROGRESS"
        cache.store[key] = "new owner"
        if fail:
            raise ForbiddenError("Refused")
        return await create(*args)

    monkeypatch.setattr(quote_service, "create_quote", overlapping)
    res = client.post(PREFIX, headers=HEADERS, json=BODY)
    assert res.status_code == (403 if fail else 201)
    assert list(cache.store.values()) == ["new owner"]


@pytest.mark.parametrize("command", ["set", "eval"])
def test_redis_failure(client, cache, monkeypatch, caplog, command):
    monkeypatch.setattr(cache, command, AsyncMock(side_effect=RedisError()))
    assert client.post(PREFIX, headers=HEADERS, json=BODY).status_code == 201
    assert len([r for r in caplog.records if r.name == "app.api.idempotency"]) == 1


def test_key_survives_a_failure_after_the_row_is_saved(client, cache, h, monkeypatch):
    h.as_(UserRole.agent)
    payment = Mock(id=uuid.uuid4())
    record = AsyncMock(return_value=payment)
    monkeypatch.setattr(payment_service, "record_premium_payment", record)
    monkeypatch.setattr(
        payment_service, "get_payment_read", AsyncMock(side_effect=ForbiddenError("Lost"))
    )
    body = {"schedule_id": str(uuid.uuid4()), "amount": "5.00", "method": "check"}
    for _ in range(2):
        assert client.post("/api/v1/payments", headers=HEADERS, json=body).status_code == 403
    record.assert_awaited_once()
    (saved,) = cache.store.values()
    assert saved.endswith(f":done:{payment.id}")
