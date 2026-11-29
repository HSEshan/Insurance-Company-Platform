"""Redis-backed rate limiting on the auth endpoints (core/rate_limit.py)."""

from __future__ import annotations

import logging

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.requests import Request

from app.api.rate_limit import client_ip
from app.core import rate_limit
from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import RateLimit, RateLimitError, bucket_key, hit
from app.core.redis_client import get_redis
from app.main import app
from app.services import auth_service, password_reset_service
from tests.test_mfa import FakeRedis

RULE = RateLimit("test", limit=3, window_seconds=60)
NOW = 1_800_000_020.0  # a fixed instant, 20 s into a 60 s window


class DownRedis:
    async def incr(self, key: str) -> int:
        raise RedisConnectionError("connection refused")

    async def expire(self, key: str, seconds: int) -> bool:
        raise RedisConnectionError("connection refused")


@pytest.fixture(autouse=True)
def _enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)


async def test_allows_up_to_the_limit_then_rejects() -> None:
    redis = FakeRedis()
    for _ in range(RULE.limit):
        await hit(redis, RULE, "ip:1.2.3.4", now=NOW)

    with pytest.raises(RateLimitError) as exc:
        await hit(redis, RULE, "ip:1.2.3.4", now=NOW)
    assert exc.value.status_code == 429
    assert exc.value.code == "RATE_LIMITED"
    assert exc.value.headers["Retry-After"] == "40"
    assert exc.value.details == {"retry_after_seconds": 40}


async def test_counter_expires_with_its_window() -> None:
    redis = FakeRedis()
    await hit(redis, RULE, "ip:1.2.3.4", now=NOW)
    key, _ = bucket_key(RULE, "ip:1.2.3.4", NOW)
    assert key.startswith("ratelimit:test:ip:1.2.3.4:")
    assert redis.ttls[key] == RULE.window_seconds


async def test_subjects_and_windows_are_independent() -> None:
    redis = FakeRedis()
    for _ in range(RULE.limit):
        await hit(redis, RULE, "ip:1.2.3.4", now=NOW)
    # Another client is unaffected...
    await hit(redis, RULE, "ip:5.6.7.8", now=NOW)
    # ...and the same client gets a fresh bucket in the next window.
    await hit(redis, RULE, "ip:1.2.3.4", now=NOW + RULE.window_seconds)


async def test_fails_open_and_logs_when_redis_is_down(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="app.core.rate_limit"):
        for _ in range(RULE.limit + 5):
            await hit(DownRedis(), RULE, "ip:1.2.3.4", now=NOW)
    assert "Rate limiter unavailable" in caplog.text


async def test_disabled_setting_skips_counting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
    redis = FakeRedis()
    for _ in range(RULE.limit + 5):
        await hit(redis, RULE, "ip:1.2.3.4", now=NOW)
    assert redis.store == {}


def _request(headers: dict[str, str], client=("10.0.0.9", 1234)) -> Request:
    scope = {
        "type": "http",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": client,
    }
    return Request(scope)


def test_client_ip_prefers_proxy_real_ip_and_ignores_forwarded_for() -> None:
    assert client_ip(_request({"X-Real-IP": "203.0.113.7"})) == "203.0.113.7"
    # The first X-Forwarded-For entry is whatever the client sent; don't trust it.
    assert client_ip(_request({"X-Forwarded-For": "1.1.1.1"})) == "10.0.0.9"
    assert client_ip(_request({}, client=None)) == "unknown"


def test_spec_endpoints_have_limits() -> None:
    limited = {
        route.path: route.dependencies
        for route in app.routes
        if getattr(route, "dependencies", None)
    }
    prefix = settings.API_V1_PREFIX
    for path in (
        "/auth/login",
        "/auth/forgot-password",
        "/auth/reset-password",
        "/auth/mfa/verify",
        "/auth/mfa/resend",
        "/auth/verify/email/send",
        "/auth/verify/email/confirm",
        "/auth/verify/phone/send",
        "/auth/verify/phone/confirm",
    ):
        assert f"{prefix}{path}" in limited, path


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    redis = FakeRedis()

    async def fake_db():
        yield None

    async def fake_redis():
        return redis

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_redis] = fake_redis
    transport = httpx.ASGITransport(app=app, client=("198.51.100.4", 5555))
    yield httpx.AsyncClient(transport=transport, base_url="http://test")
    app.dependency_overrides.clear()


async def test_login_returns_429_envelope_after_the_limit(client, monkeypatch) -> None:
    calls = 0

    async def fake_authenticate(_db, _redis, _email, _password):
        nonlocal calls
        calls += 1
        raise auth_service.AuthError("Invalid email or password.")

    monkeypatch.setattr(auth_service, "authenticate", fake_authenticate)
    body = {"email": "someone@insureco.com", "password": "wrong-password"}
    url = f"{settings.API_V1_PREFIX}/auth/login"

    async with client:
        for _ in range(rate_limit.LOGIN.limit):
            assert (await client.post(url, json=body)).status_code == 401
        blocked = await client.post(url, json=body)

    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    payload = blocked.json()
    assert payload["success"] is False
    assert payload["error"]["code"] == "RATE_LIMITED"
    # The limiter runs before the handler, so the blocked attempt never checks a password.
    assert calls == rate_limit.LOGIN.limit


async def test_forgot_password_is_limited_per_client(client, monkeypatch) -> None:
    async def fake_request_reset(_db, _redis, _email):
        return "If that address has an account, a link is on its way."

    monkeypatch.setattr(password_reset_service, "request_reset", fake_request_reset)
    url = f"{settings.API_V1_PREFIX}/auth/forgot-password"

    async with client:
        for i in range(rate_limit.FORGOT_PASSWORD.limit):
            ok = await client.post(url, json={"email": f"user{i}@insureco.com"})
            assert ok.status_code == 200
        # Rotating the address doesn't help: the bucket is per client.
        blocked = await client.post(url, json={"email": "other@insureco.com"})

    assert blocked.status_code == 429
