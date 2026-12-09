"""A password change or reset revokes every session issued before it.

Access and refresh tokens carry ``pwf``, a keyed fingerprint of the password
hash; ``get_current_user`` and ``refresh_tokens`` reject a token whose
fingerprint no longer matches, so a stolen session dies once the owner resets.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from app.api.deps import get_current_user
from app.core.exceptions import AuthError
from app.core.security import create_access_token, create_refresh_token, decode_token
from app.schemas.user import ChangePasswordRequest
from app.services import auth_service, password_reset_service
from tests.test_mfa import FakeRedis, make_user
from tests.test_password_reset import FakeSession


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


async def _assert_session_dead(user, tokens) -> None:
    with pytest.raises(HTTPException) as exc:
        await get_current_user(_bearer(tokens.access_token), FakeSession(user), FakeRedis())
    assert exc.value.status_code == 401
    with pytest.raises(AuthError) as err:
        await auth_service.refresh_tokens(FakeSession(user), FakeRedis(), tokens.refresh_token)
    assert err.value.code == "INVALID_REFRESH"


async def test_fresh_tokens_work_for_access_and_refresh() -> None:
    user = make_user()
    tokens = auth_service._build_token_pair(user)

    access = _bearer(tokens.access_token)
    assert await get_current_user(access, FakeSession(user), FakeRedis()) is user
    renewed = await auth_service.refresh_tokens(
        FakeSession(user), FakeRedis(), tokens.refresh_token
    )
    old_pwf = decode_token(tokens.refresh_token)["pwf"]
    assert decode_token(renewed.refresh_token)["pwf"] == old_pwf


async def test_password_reset_revokes_existing_sessions() -> None:
    user = make_user()
    stolen = auth_service._build_token_pair(user)
    link = password_reset_service.build_reset_token(user)

    await password_reset_service.reset_password(
        FakeSession(user), FakeRedis(), link, "N3w-password!"
    )

    await _assert_session_dead(user, stolen)
    # A login after the reset gets a working session.
    fresh = auth_service._build_token_pair(user)
    access = _bearer(fresh.access_token)
    assert await get_current_user(access, FakeSession(user), FakeRedis()) is user


async def test_password_change_revokes_other_sessions_but_keeps_caller_signed_in() -> None:
    user = make_user()
    stolen = auth_service._build_token_pair(user)

    result = await auth_service.change_password(
        FakeSession(user),
        user,
        ChangePasswordRequest(current_password="Passw0rd!", new_password="N3w-password!"),
    )

    await _assert_session_dead(user, stolen)
    current = _bearer(result.tokens.access_token)
    assert await get_current_user(current, FakeSession(user), FakeRedis()) is user
    renewed = await auth_service.refresh_tokens(
        FakeSession(user), FakeRedis(), result.tokens.refresh_token
    )
    assert renewed.access_token


async def test_tokens_without_a_fingerprint_are_rejected() -> None:
    """Tokens minted before this change (or without ``pwf``) can't be used."""
    user = make_user()
    with pytest.raises(HTTPException):
        await get_current_user(
            _bearer(create_access_token(str(user.id))), FakeSession(user), FakeRedis()
        )
    with pytest.raises(AuthError):
        await auth_service.refresh_tokens(
            FakeSession(user), FakeRedis(), create_refresh_token(str(user.id))
        )
