"""Logout revokes the session server-side through a Redis blocklist.

Token pairs carry a ``sid``; ``/auth/refresh`` keeps it, so blocklisting it
kills every access and refresh token of that session. Tokens minted before
``sid`` existed fall back to their ``jti``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from redis.exceptions import ConnectionError as RedisConnectionError

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import AppError, AuthError
from app.core.redis_client import get_redis
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    password_fingerprint,
)
from app.main import app
from app.models.user import User
from app.schemas.auth import TokenPair
from app.services import auth_service, session_service
from tests.test_mfa import FakeRedis, make_user
from tests.test_password_reset import FakeSession

API = "/api/v1"


@pytest.fixture(autouse=True)
def _reset_blocklist_breaker() -> None:
    # A Redis-down test opens the check for a pause; don't leak it into others.
    session_service._skip_checks_until = 0.0


class HungRedis:
    """Accepts the command and never answers, like a Redis that stopped responding."""

    def __init__(self) -> None:
        self.calls = 0

    async def exists(self, *_keys: str) -> int:
        self.calls += 1
        await asyncio.sleep(30)
        return 0


class DownRedis:
    """Every command fails the way an unreachable Redis does."""

    async def exists(self, *_keys: str) -> int:
        raise RedisConnectionError("Redis is down")

    async def set(self, *_args: Any, **_kwargs: Any) -> None:
        raise RedisConnectionError("Redis is down")


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


async def _access_ok(user: User, redis: Any, token: str) -> bool:
    try:
        return await get_current_user(_bearer(token), FakeSession(user), redis) is user
    except HTTPException as exc:
        assert exc.status_code == 401
        return False


async def _refresh_ok(user: User, redis: Any, token: str) -> bool:
    try:
        await auth_service.refresh_tokens(FakeSession(user), redis, token)
    except AuthError as exc:
        assert exc.code == "INVALID_REFRESH"
        return False
    return True


def _legacy_pair(user: User) -> TokenPair:
    """Tokens as issued before ``sid``: ``jti`` and ``pwf`` only."""
    pwf = {"pwf": password_fingerprint(user.hashed_password)}
    claims = {"role": user.role.value, "email": user.email, **pwf}
    return TokenPair(
        access_token=create_access_token(str(user.id), extra_claims=claims),
        refresh_token=create_refresh_token(str(user.id), extra_claims=pwf),
        expires_in=900,
    )


# --------------------------------------------------------------------------- #
# Session ids                                                                  #
# --------------------------------------------------------------------------- #
def test_pair_shares_a_session_id_and_each_login_gets_a_new_one() -> None:
    user = make_user()
    first = auth_service._build_token_pair(user)
    second = auth_service._build_token_pair(user)

    sid = decode_token(first.access_token)["sid"]
    assert decode_token(first.refresh_token)["sid"] == sid
    assert decode_token(second.access_token)["sid"] != sid
    assert decode_token(first.access_token)["jti"] != decode_token(first.refresh_token)["jti"]


async def test_refresh_keeps_the_session_id() -> None:
    user = make_user()
    tokens = auth_service._build_token_pair(user)

    renewed = await auth_service.refresh_tokens(
        FakeSession(user), FakeRedis(), tokens.refresh_token
    )

    sid = decode_token(tokens.refresh_token)["sid"]
    assert decode_token(renewed.access_token)["sid"] == sid
    assert decode_token(renewed.refresh_token)["sid"] == sid


# --------------------------------------------------------------------------- #
# Logout                                                                       #
# --------------------------------------------------------------------------- #
async def test_logout_revokes_access_and_refresh_tokens() -> None:
    user, redis = make_user(), FakeRedis()
    tokens = auth_service._build_token_pair(user)
    assert await _access_ok(user, redis, tokens.access_token)

    await auth_service.logout(redis, user, tokens.access_token, tokens.refresh_token)

    assert not await _access_ok(user, redis, tokens.access_token)
    assert not await _refresh_ok(user, redis, tokens.refresh_token)


async def test_logout_without_refresh_token_still_ends_the_session() -> None:
    user, redis = make_user(), FakeRedis()
    tokens = auth_service._build_token_pair(user)

    await auth_service.logout(redis, user, tokens.access_token, None)

    assert not await _refresh_ok(user, redis, tokens.refresh_token)


async def test_logout_also_revokes_refresh_tokens_rotated_away_earlier() -> None:
    """A thief holding an older refresh token of the session is cut off too."""
    user, redis = make_user(), FakeRedis()
    stolen = auth_service._build_token_pair(user)
    current = await auth_service.refresh_tokens(FakeSession(user), redis, stolen.refresh_token)

    await auth_service.logout(redis, user, current.access_token, current.refresh_token)

    assert not await _refresh_ok(user, redis, stolen.refresh_token)
    assert not await _access_ok(user, redis, stolen.access_token)


async def test_logout_leaves_other_sessions_signed_in() -> None:
    user, redis = make_user(), FakeRedis()
    phone = auth_service._build_token_pair(user)
    laptop = auth_service._build_token_pair(user)

    await auth_service.logout(redis, user, laptop.access_token, laptop.refresh_token)

    assert await _access_ok(user, redis, phone.access_token)
    assert await _refresh_ok(user, redis, phone.refresh_token)


async def test_blocklist_entry_outlives_every_token_of_the_session() -> None:
    user, redis = make_user(), FakeRedis()
    tokens = auth_service._build_token_pair(user)

    await auth_service.logout(redis, user, tokens.access_token, tokens.refresh_token)

    assert list(redis.ttls.values()) == [settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400]


async def test_someone_elses_or_broken_refresh_token_is_ignored() -> None:
    user, other, redis = make_user(), make_user(), FakeRedis()
    mine = auth_service._build_token_pair(user)
    theirs = auth_service._build_token_pair(other)

    await auth_service.logout(redis, user, mine.access_token, theirs.refresh_token)
    await auth_service.logout(redis, user, mine.access_token, "not-a-jwt")
    # The caller's access token is not a refresh token: nothing extra revoked.
    await auth_service.logout(redis, user, mine.access_token, mine.access_token)

    assert await _refresh_ok(other, redis, theirs.refresh_token)
    assert len(redis.store) == 1


# --------------------------------------------------------------------------- #
# Tokens issued before session ids                                             #
# --------------------------------------------------------------------------- #
async def test_legacy_tokens_keep_working_until_logged_out() -> None:
    user, redis = make_user(), FakeRedis()
    legacy = _legacy_pair(user)
    assert "sid" not in decode_token(legacy.access_token)

    assert await _access_ok(user, redis, legacy.access_token)
    assert await _refresh_ok(user, redis, legacy.refresh_token)

    await auth_service.logout(redis, user, legacy.access_token, legacy.refresh_token)

    assert not await _access_ok(user, redis, legacy.access_token)
    assert not await _refresh_ok(user, redis, legacy.refresh_token)


async def test_refreshed_legacy_session_is_revoked_with_its_original_token() -> None:
    user, redis = make_user(), FakeRedis()
    legacy = _legacy_pair(user)
    renewed = await auth_service.refresh_tokens(FakeSession(user), redis, legacy.refresh_token)
    legacy_jti = decode_token(legacy.refresh_token)["jti"]
    assert decode_token(renewed.refresh_token)["sid"] == legacy_jti

    await auth_service.logout(redis, user, renewed.access_token, renewed.refresh_token)

    assert not await _refresh_ok(user, redis, legacy.refresh_token)
    assert not await _refresh_ok(user, redis, renewed.refresh_token)


# --------------------------------------------------------------------------- #
# Redis outage                                                                 #
# --------------------------------------------------------------------------- #
async def test_revocation_check_fails_open_when_redis_is_down() -> None:
    user = make_user()
    tokens = auth_service._build_token_pair(user)

    assert await _access_ok(user, DownRedis(), tokens.access_token)
    assert await _refresh_ok(user, DownRedis(), tokens.refresh_token)


async def test_logout_reports_503_when_redis_is_down() -> None:
    user = make_user()
    tokens = auth_service._build_token_pair(user)

    with pytest.raises(AppError) as exc:
        await auth_service.logout(DownRedis(), user, tokens.access_token, tokens.refresh_token)
    assert exc.value.status_code == 503
    assert exc.value.code == "LOGOUT_UNAVAILABLE"


def test_session_id_falls_back_to_jti() -> None:
    assert session_service.session_id({"sid": "s", "jti": "j"}) == "s"
    assert session_service.session_id({"jti": "j"}) == "j"
    assert session_service.session_id({"sid": "", "jti": None}) is None


# --------------------------------------------------------------------------- #
# HTTP route                                                                   #
# --------------------------------------------------------------------------- #
@pytest.fixture
async def http() -> AsyncIterator[tuple[httpx.AsyncClient, User, FakeRedis]]:
    user, redis = make_user(), FakeRedis()
    app.dependency_overrides[get_db] = lambda: FakeSession(user)
    app.dependency_overrides[get_redis] = lambda: redis
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, user, redis
    app.dependency_overrides.clear()


async def test_logout_route_ends_the_session(
    http: tuple[httpx.AsyncClient, User, FakeRedis],
) -> None:
    client, user, _redis = http
    tokens = auth_service._build_token_pair(user)
    auth = {"Authorization": f"Bearer {tokens.access_token}"}

    assert (await client.get(f"{API}/auth/me", headers=auth)).status_code == 200
    response = await client.post(
        f"{API}/auth/logout", headers=auth, json={"refresh_token": tokens.refresh_token}
    )
    assert response.status_code == 200, response.text

    assert (await client.get(f"{API}/auth/me", headers=auth)).status_code == 401
    refreshed = await client.post(
        f"{API}/auth/refresh", json={"refresh_token": tokens.refresh_token}
    )
    assert refreshed.status_code == 401
    assert refreshed.json()["error"]["code"] == "INVALID_REFRESH"


async def test_logout_route_accepts_an_empty_body(
    http: tuple[httpx.AsyncClient, User, FakeRedis],
) -> None:
    client, user, _redis = http
    tokens = auth_service._build_token_pair(user)
    auth = {"Authorization": f"Bearer {tokens.access_token}"}

    assert (await client.post(f"{API}/auth/logout", headers=auth)).status_code == 200
    assert (await client.get(f"{API}/auth/me", headers=auth)).status_code == 401


async def test_logout_route_requires_a_bearer_token(
    http: tuple[httpx.AsyncClient, User, FakeRedis],
) -> None:
    client, _user, redis = http
    assert (await client.post(f"{API}/auth/logout")).status_code == 401
    assert redis.store == {}


async def test_hung_redis_costs_the_check_budget_then_is_skipped() -> None:
    user, redis = make_user(), HungRedis()
    tokens = auth_service._build_token_pair(user)

    started = time.monotonic()
    assert await _access_ok(user, redis, tokens.access_token)
    first = time.monotonic() - started
    assert first < 1.0, "the check must not wait for the client's 5 s socket timeout"

    started = time.monotonic()
    assert await _access_ok(user, redis, tokens.access_token)
    assert time.monotonic() - started < 0.1
    assert redis.calls == 1, "after a failure the check is skipped for a pause"


async def test_check_resumes_after_the_pause() -> None:
    user, redis = make_user(), FakeRedis()
    tokens = auth_service._build_token_pair(user)
    await auth_service.logout(redis, user, tokens.access_token, tokens.refresh_token)

    session_service._skip_checks_until = time.monotonic() + 60
    assert await _access_ok(user, redis, tokens.access_token)  # open during the pause
    session_service._skip_checks_until = 0.0
    assert not await _access_ok(user, redis, tokens.access_token)


async def test_logout_with_an_access_token_that_just_expired_still_ends_the_session() -> None:
    user, redis = make_user(), FakeRedis()
    tokens = auth_service._build_token_pair(user)
    await auth_service.logout(redis, user, "expired-or-garbled", tokens.refresh_token)
    assert not await _refresh_ok(user, redis, tokens.refresh_token)
