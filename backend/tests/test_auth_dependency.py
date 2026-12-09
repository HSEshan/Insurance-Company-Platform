"""``get_current_user`` rejects every malformed or misused token.

Every authenticated route depends on it, so each rejection branch is pinned:
missing/garbled/expired tokens, non-access token types, tokens without a usable
subject, deleted and deactivated users. ``require_roles`` is pinned too.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from app.api.deps import get_current_user, get_optional_user, require_roles
from app.core.config import settings
from app.core.security import (
    create_mfa_token,
    create_refresh_token,
    password_fingerprint,
)
from app.models.enums import UserRole
from app.services import auth_service, password_reset_service
from tests.test_mfa import FakeRedis, make_user
from tests.test_password_reset import FakeSession


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _sign(payload: dict) -> str:
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def _access_payload(user, **overrides) -> dict:
    now = datetime.now(UTC)
    payload = {
        "sub": str(user.id),
        "type": "access",
        "iat": now,
        "exp": now + timedelta(minutes=5),
        "jti": str(uuid.uuid4()),
        "pwf": password_fingerprint(user.hashed_password),
    }
    payload.update(overrides)
    return payload


async def _rejected(token: str | None, db: FakeSession) -> HTTPException:
    creds = _bearer(token) if token is not None else None
    with pytest.raises(HTTPException) as exc:
        await get_current_user(creds, db, FakeRedis())
    return exc.value


async def test_missing_token_is_401_with_bearer_challenge() -> None:
    err = await _rejected(None, FakeSession(make_user()))
    assert err.status_code == 401
    assert err.headers == {"WWW-Authenticate": "Bearer"}


@pytest.mark.parametrize("token", ["not-a-jwt", "a.b.c", ""])
async def test_garbled_token_is_401(token: str) -> None:
    err = await _rejected(token, FakeSession(make_user()))
    assert err.status_code == 401
    assert err.detail == "Invalid or expired token"


async def test_expired_token_is_401() -> None:
    user = make_user()
    past = datetime.now(UTC) - timedelta(hours=1)
    token = _sign(_access_payload(user, iat=past - timedelta(minutes=5), exp=past))
    err = await _rejected(token, FakeSession(user))
    assert err.status_code == 401
    assert err.detail == "Invalid or expired token"


async def test_token_signed_with_another_key_is_401() -> None:
    user = make_user()
    forged = jwt.encode(
        _access_payload(user), "not-the-server-secret-" * 2, algorithm=settings.JWT_ALGORITHM
    )
    err = await _rejected(forged, FakeSession(user))
    assert err.status_code == 401


async def test_unsigned_alg_none_token_is_401() -> None:
    user = make_user(role=UserRole.super_admin)
    forged = jwt.encode(_access_payload(user), key=None, algorithm="none")
    err = await _rejected(forged, FakeSession(user))
    assert err.status_code == 401


async def test_refresh_token_cannot_call_the_api() -> None:
    user = make_user()
    pwf = {"pwf": password_fingerprint(user.hashed_password)}
    err = await _rejected(create_refresh_token(str(user.id), pwf), FakeSession(user))
    assert err.status_code == 401
    assert err.detail == "Invalid token type"


async def test_mfa_challenge_token_cannot_call_the_api() -> None:
    """A password-only (pre-2FA) token must not grant an API session."""
    user = make_user()
    err = await _rejected(create_mfa_token(str(user.id)), FakeSession(user))
    assert err.status_code == 401
    assert err.detail == "Invalid token type"


async def test_password_reset_token_cannot_call_the_api() -> None:
    user = make_user()
    token = password_reset_service.build_reset_token(user)
    err = await _rejected(token, FakeSession(user))
    assert err.status_code == 401


async def test_token_without_subject_is_401() -> None:
    user = make_user()
    payload = _access_payload(user)
    del payload["sub"]
    err = await _rejected(_sign(payload), FakeSession(user))
    assert err.status_code == 401


@pytest.mark.parametrize("sub", ["admin", "1", "00000000-0000-0000-0000"])
async def test_non_uuid_subject_is_401(sub: str) -> None:
    user = make_user()
    err = await _rejected(_sign(_access_payload(user, sub=sub)), FakeSession(user))
    assert err.status_code == 401


async def test_deleted_user_is_401() -> None:
    user = make_user()
    token = auth_service._build_token_pair(user).access_token
    err = await _rejected(token, FakeSession(None))
    assert err.status_code == 401
    assert err.detail == "User no longer exists"


async def test_deactivated_user_is_403_even_with_a_valid_token() -> None:
    user = make_user(role=UserRole.agent)
    token = auth_service._build_token_pair(user).access_token
    user.is_active = False
    err = await _rejected(token, FakeSession(user))
    assert err.status_code == 403
    assert err.detail == "Account is deactivated"


async def test_role_claim_in_token_is_not_trusted() -> None:
    """The role comes from the database row, not the (signed) token claims."""
    user = make_user(role=UserRole.customer)
    token = _sign(_access_payload(user, role=UserRole.super_admin.value))
    resolved = await get_current_user(_bearer(token), FakeSession(user), FakeRedis())
    assert resolved.role == UserRole.customer
    with pytest.raises(HTTPException) as exc:
        await require_roles(UserRole.super_admin)(resolved)
    assert exc.value.status_code == 403


async def test_optional_user_is_none_without_a_token() -> None:
    assert await get_optional_user(None, FakeSession(make_user()), FakeRedis()) is None


async def test_optional_user_still_rejects_a_bad_token() -> None:
    """An invalid token is a 401, not a silent downgrade to anonymous."""
    with pytest.raises(HTTPException) as exc:
        await get_optional_user(_bearer("garbage"), FakeSession(make_user()), FakeRedis())
    assert exc.value.status_code == 401


async def test_optional_user_resolves_a_valid_token() -> None:
    user = make_user()
    token = auth_service._build_token_pair(user).access_token
    assert await get_optional_user(_bearer(token), FakeSession(user), FakeRedis()) is user


@pytest.mark.parametrize("role", list(UserRole))
async def test_require_roles_allows_only_listed_roles(role: UserRole) -> None:
    checker = require_roles(UserRole.manager, UserRole.super_admin)
    user = make_user(role=role)
    if role in {UserRole.manager, UserRole.super_admin}:
        assert await checker(user) is user
    else:
        with pytest.raises(HTTPException) as exc:
            await checker(user)
        assert exc.value.status_code == 403
