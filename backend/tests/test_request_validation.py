"""Bad request values get a clean 422 that never repeats what was sent."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest

from app.api.deps import get_current_user
from app.core.database import get_db
from app.core.redis_client import get_redis
from app.main import app
from app.models.enums import UserRole
from tests.test_mfa import FakeRedis, make_user

API = "/api/v1"
JSON = {"Content-Type": "application/json"}


@pytest.fixture
def as_role() -> Iterator[Any]:
    def sign_in(role: UserRole) -> None:
        user = make_user()
        user.role = role
        app.dependency_overrides[get_current_user] = lambda: user

    app.dependency_overrides[get_db] = lambda: None
    app.dependency_overrides[get_redis] = lambda: FakeRedis()
    yield sign_in
    app.dependency_overrides.clear()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    # Unhandled errors come back as a 500 like in production.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_validation_errors_do_not_repeat_the_ssn_or_password(as_role, client) -> None:
    as_role(UserRole.agent)
    # A missing field makes pydantic report the whole body as the bad input.
    response = await client.post(
        f"{API}/customers",
        json={"ssn": "123-45-6789", "password": "S3cret-pass", "first_name": "A"},
    )
    assert response.status_code == 422
    errors = response.json()["error"]["details"]["errors"]
    assert ["body", "email"] in [e["loc"] for e in errors]
    assert all(e["msg"] and e["type"] for e in errors)
    assert "123-45-6789" not in response.text
    assert "S3cret-pass" not in response.text


@pytest.mark.parametrize("value", ["NaN", "Infinity", "1e30", "10000000000"])
async def test_impossible_claim_amount_is_a_422(as_role, client, value) -> None:
    as_role(UserRole.customer)
    body = (
        f'{{"policy_id": "{uuid.uuid4()}", "claim_type": "auto_collision", '
        f'"incident_date": "2026-01-01", "description": "Rear-ended at a light", '
        f'"estimated_damage": {value}}}'
    )
    response = await client.post(f"{API}/claims", content=body, headers=JSON)
    assert response.status_code == 422
    [error] = response.json()["error"]["details"]["errors"]
    assert error["loc"] == ["body", "estimated_damage"]


def test_every_page_number_is_bounded() -> None:
    """An unbounded page becomes an OFFSET too large for Postgres, i.e. a 500."""
    unbounded = [
        path
        for path, item in app.openapi()["paths"].items()
        for operation in item.values()
        for param in operation.get("parameters", [])
        if param["name"] == "page" and "maximum" not in param["schema"]
    ]
    assert unbounded == []
