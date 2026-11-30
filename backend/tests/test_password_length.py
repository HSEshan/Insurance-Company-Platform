"""Passwords are capped at bcrypt's 72-byte limit (UTF-8 bytes, not characters).

bcrypt 5 raises on longer input, which used to surface as a 500 from every
endpoint that hashes a password. These tests drive the real routes through the
ASGI app with the database, Redis and current user swapped for fakes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from app.api.deps import get_current_user
from app.core.database import get_db
from app.core.exceptions import AppError
from app.core.redis_client import get_redis
from app.core.security import hash_password, verify_password
from app.main import app
from app.models.enums import UserRole
from app.schemas.auth import RegisterRequest, ResetPasswordRequest
from app.schemas.customer import CustomerCreate
from app.schemas.password import PASSWORD_TOO_LONG_MESSAGE
from app.schemas.user import ChangePasswordRequest
from app.services import auth_service, customer_service
from tests.test_mfa import FakeRedis, make_user
from tests.test_password_reset import FakeSession, RecordingSender, _token_from

# "é" is two bytes in UTF-8: 36 of them is exactly 72 bytes, one more ASCII
# character tips it to 73. Both are well under the 128-character limit.
AT_LIMIT = "é" * 36
OVER_LIMIT = AT_LIMIT + "a"
ASCII_OVER_LIMIT = "a" * 100

API = "/api/v1"


def _register_body(password: str) -> dict[str, Any]:
    return {
        "email": "new@example.com",
        "password": password,
        "first_name": "New",
        "last_name": "Person",
        "date_of_birth": "1990-01-01",
    }


def _customer_body(password: str) -> dict[str, Any]:
    return {
        "email": "cust@example.com",
        "password": password,
        "first_name": "Cust",
        "last_name": "Omer",
        "date_of_birth": "1985-05-05",
    }


def _assert_too_long(response: httpx.Response) -> None:
    assert response.status_code == 422, response.text
    errors = response.json()["error"]["details"]["errors"]
    assert any(PASSWORD_TOO_LONG_MESSAGE in e["msg"] for e in errors), errors


class _Reached(AppError):
    """Raised by stubbed services once validation and hashing have succeeded."""

    def __init__(self) -> None:
        super().__init__("reached", code="REACHED", status_code=418)


@pytest.fixture
def overrides() -> AsyncIterator[dict[Any, Any]]:
    app.dependency_overrides.clear()
    yield app.dependency_overrides
    app.dependency_overrides.clear()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# --------------------------------------------------------------------------- #
# Schemas                                                                      #
# --------------------------------------------------------------------------- #
def test_byte_limit_is_utf8_not_characters() -> None:
    assert len(AT_LIMIT.encode("utf-8")) == 72
    assert len(OVER_LIMIT.encode("utf-8")) == 73
    ResetPasswordRequest(token="t", new_password=AT_LIMIT)
    with pytest.raises(ValidationError, match="at most 72 bytes"):
        ResetPasswordRequest(token="t", new_password=OVER_LIMIT)


def test_current_password_is_not_byte_limited() -> None:
    # Only verified, never hashed: a long one just fails verification.
    ChangePasswordRequest(current_password=ASCII_OVER_LIMIT, new_password="Passw0rd!")


def test_password_at_limit_hashes_and_verifies() -> None:
    hashed = hash_password(AT_LIMIT)
    assert verify_password(AT_LIMIT, hashed)
    assert not verify_password(OVER_LIMIT, hashed)


# --------------------------------------------------------------------------- #
# Register                                                                     #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("password", [OVER_LIMIT, ASCII_OVER_LIMIT])
async def test_register_rejects_long_password(
    client: httpx.AsyncClient, overrides: dict[Any, Any], password: str
) -> None:
    overrides[get_db] = lambda: FakeSession()
    _assert_too_long(await client.post(f"{API}/auth/register", json=_register_body(password)))


async def test_register_accepts_password_at_limit(
    client: httpx.AsyncClient,
    overrides: dict[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_register(_db: Any, payload: RegisterRequest) -> Any:
        assert verify_password(payload.password, hash_password(payload.password))
        raise _Reached()

    monkeypatch.setattr(auth_service, "register_customer", fake_register)
    overrides[get_db] = lambda: FakeSession()
    response = await client.post(f"{API}/auth/register", json=_register_body(AT_LIMIT))
    assert response.status_code == 418, response.text


# --------------------------------------------------------------------------- #
# Agent creates a customer login                                               #
# --------------------------------------------------------------------------- #
async def test_create_customer_rejects_long_password(
    client: httpx.AsyncClient, overrides: dict[Any, Any]
) -> None:
    overrides[get_db] = lambda: FakeSession()
    overrides[get_current_user] = lambda: make_user(role=UserRole.agent)
    _assert_too_long(await client.post(f"{API}/customers", json=_customer_body(OVER_LIMIT)))


async def test_create_customer_accepts_password_at_limit(
    client: httpx.AsyncClient,
    overrides: dict[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_create(_db: Any, payload: CustomerCreate, **_kw: Any) -> Any:
        assert verify_password(payload.password, hash_password(payload.password))
        raise _Reached()

    monkeypatch.setattr(customer_service, "create_customer", fake_create)
    overrides[get_db] = lambda: FakeSession()
    overrides[get_current_user] = lambda: make_user(role=UserRole.agent)
    response = await client.post(f"{API}/customers", json=_customer_body(AT_LIMIT))
    assert response.status_code == 418, response.text


# --------------------------------------------------------------------------- #
# Change password                                                              #
# --------------------------------------------------------------------------- #
async def test_change_password_rejects_long_new_password(
    client: httpx.AsyncClient, overrides: dict[Any, Any]
) -> None:
    user = make_user()
    overrides[get_db] = lambda: FakeSession(user)
    overrides[get_current_user] = lambda: user
    response = await client.post(
        f"{API}/auth/change-password",
        json={"current_password": "Passw0rd!", "new_password": OVER_LIMIT},
    )
    _assert_too_long(response)
    assert verify_password("Passw0rd!", user.hashed_password)


async def test_change_password_accepts_new_password_at_limit(
    client: httpx.AsyncClient, overrides: dict[Any, Any]
) -> None:
    user = make_user()
    overrides[get_db] = lambda: FakeSession(user)
    overrides[get_current_user] = lambda: user
    response = await client.post(
        f"{API}/auth/change-password",
        json={"current_password": "Passw0rd!", "new_password": AT_LIMIT},
    )
    assert response.status_code == 200, response.text
    assert verify_password(AT_LIMIT, user.hashed_password)


async def test_change_password_with_long_current_password_is_401(
    client: httpx.AsyncClient, overrides: dict[Any, Any]
) -> None:
    user = make_user()
    overrides[get_db] = lambda: FakeSession(user)
    overrides[get_current_user] = lambda: user
    response = await client.post(
        f"{API}/auth/change-password",
        json={"current_password": ASCII_OVER_LIMIT, "new_password": "N3w-password!"},
    )
    assert response.status_code == 401, response.text


# --------------------------------------------------------------------------- #
# Reset password                                                               #
# --------------------------------------------------------------------------- #
async def _reset_token(user: Any, redis: FakeRedis, monkeypatch: pytest.MonkeyPatch) -> str:
    from app.core.config import settings
    from app.services import password_reset_service

    sender = RecordingSender()
    monkeypatch.setattr(password_reset_service, "get_email_sender", lambda: sender)
    monkeypatch.setattr(settings, "DEMO_MODE_ENABLED", False)
    await password_reset_service.request_reset(FakeSession(user), redis, user.email)
    return _token_from(sender.sent[-1]["body"])


async def test_reset_password_rejects_long_password(
    client: httpx.AsyncClient,
    overrides: dict[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, redis = make_user(), FakeRedis()
    token = await _reset_token(user, redis, monkeypatch)
    overrides[get_db] = lambda: FakeSession(user)
    overrides[get_redis] = lambda: redis
    response = await client.post(
        f"{API}/auth/reset-password", json={"token": token, "new_password": OVER_LIMIT}
    )
    _assert_too_long(response)
    assert verify_password("Passw0rd!", user.hashed_password)


async def test_reset_password_accepts_password_at_limit(
    client: httpx.AsyncClient,
    overrides: dict[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, redis = make_user(), FakeRedis()
    token = await _reset_token(user, redis, monkeypatch)
    overrides[get_db] = lambda: FakeSession(user)
    overrides[get_redis] = lambda: redis
    response = await client.post(
        f"{API}/auth/reset-password", json={"token": token, "new_password": AT_LIMIT}
    )
    assert response.status_code == 200, response.text
    assert verify_password(AT_LIMIT, user.hashed_password)


# --------------------------------------------------------------------------- #
# Login                                                                        #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("password", [OVER_LIMIT, ASCII_OVER_LIMIT, AT_LIMIT + "é"])
async def test_login_with_long_password_is_401_not_500(
    client: httpx.AsyncClient, overrides: dict[Any, Any], password: str
) -> None:
    user = make_user(hashed_password=hash_password(AT_LIMIT))
    overrides[get_db] = lambda: FakeSession(user)
    overrides[get_redis] = lambda: FakeRedis()
    response = await client.post(
        f"{API}/auth/login", json={"email": user.email, "password": password}
    )
    assert response.status_code == 401, response.text


async def test_login_with_password_at_limit_succeeds(
    client: httpx.AsyncClient, overrides: dict[Any, Any]
) -> None:
    user = make_user(hashed_password=hash_password(AT_LIMIT))
    overrides[get_db] = lambda: FakeSession(user)
    overrides[get_redis] = lambda: FakeRedis()
    response = await client.post(
        f"{API}/auth/login", json={"email": user.email, "password": AT_LIMIT}
    )
    assert response.status_code == 200, response.text
