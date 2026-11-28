"""Unit tests for the forgot-password / reset-password flow.

No database or Redis: a tiny fake session hands back one transient user, and
Redis is the in-memory stand-in from the 2FA tests.
"""

from __future__ import annotations

import re
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import jwt
import pytest

from app.core.config import settings
from app.core.exceptions import AppError, AuthError
from app.core.security import (
    _create_token,
    create_access_token,
    decode_token,
    hash_password,
    verify_password,
)
from app.services import auth_service, password_reset_service
from app.services.delivery import DeliveryReceipt
from tests.test_mfa import FakeRedis, make_user


class FakeSession:
    def __init__(self, user=None) -> None:
        self.user = user
        self.added: list[object] = []
        self.commits = 0

    async def scalar(self, _statement):
        return self.user

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, _obj) -> None:
        return None

    def actions(self) -> list[str]:
        return [getattr(row, "action", "") for row in self.added]


class RecordingSender:
    name = "recording"

    def __init__(self) -> None:
        self.sent: list[dict[str, str]] = []

    async def send(self, *, to: str, subject: str, body: str) -> DeliveryReceipt:
        self.sent.append({"to": to, "subject": subject, "body": body})
        return DeliveryReceipt("email", self.name, to, delivered=True, simulated=True)


@pytest.fixture
def redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def sender(monkeypatch: pytest.MonkeyPatch) -> RecordingSender:
    recorder = RecordingSender()
    monkeypatch.setattr(password_reset_service, "get_email_sender", lambda: recorder)
    monkeypatch.setattr(settings, "DEMO_MODE_ENABLED", False)
    return recorder


def _token_from(body: str) -> str:
    match = re.search(r"https?://\S+/reset-password\?\S+", body)
    assert match, body
    return parse_qs(urlparse(match.group(0)).query)["token"][0]


# --------------------------------------------------------------------------- #
# Requesting a reset                                                           #
# --------------------------------------------------------------------------- #
async def test_request_emails_a_signed_link(redis: FakeRedis, sender: RecordingSender) -> None:
    user = make_user()
    db = FakeSession(user)

    message = await password_reset_service.request_reset(db, redis, "Pat@Example.com")

    assert message == password_reset_service.GENERIC_MESSAGE
    assert len(sender.sent) == 1
    assert sender.sent[0]["to"] == user.email
    payload = decode_token(_token_from(sender.sent[0]["body"]))
    assert payload["type"] == "password_reset"
    assert payload["sub"] == str(user.id)
    lifetime = payload["exp"] - payload["iat"]
    assert lifetime == settings.PASSWORD_RESET_TTL_MINUTES * 60
    assert "auth.password_reset_requested" in db.actions()


@pytest.mark.parametrize("case", ["unknown", "inactive"])
async def test_request_for_ineligible_account_looks_identical(
    redis: FakeRedis, sender: RecordingSender, case: str
) -> None:
    user = None if case == "unknown" else make_user(is_active=False)

    message = await password_reset_service.request_reset(
        FakeSession(user), redis, "pat@example.com"
    )

    assert message == password_reset_service.GENERIC_MESSAGE
    assert sender.sent == []


async def test_request_is_throttled_per_address(
    redis: FakeRedis, sender: RecordingSender
) -> None:
    db = FakeSession(make_user())
    first = await password_reset_service.request_reset(db, redis, "pat@example.com")
    second = await password_reset_service.request_reset(db, redis, "PAT@example.com")

    # Same answer both times, but only one email goes out.
    assert first == second == password_reset_service.GENERIC_MESSAGE
    assert len(sender.sent) == 1


async def test_shared_demo_accounts_get_no_link(
    redis: FakeRedis, sender: RecordingSender, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DEMO_MODE_ENABLED", True)
    demo = make_user(email="customer@insureco.com")

    await password_reset_service.request_reset(FakeSession(demo), redis, demo.email)

    assert sender.sent == []


async def test_link_is_never_echoed_even_when_simulated_codes_are(
    redis: FakeRedis, sender: RecordingSender, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "OTP_EXPOSE_SIMULATED_CODES", True)
    message = await password_reset_service.request_reset(
        FakeSession(make_user()), redis, "pat@example.com"
    )
    token = _token_from(sender.sent[0]["body"])
    assert token not in message


# --------------------------------------------------------------------------- #
# Applying a reset                                                             #
# --------------------------------------------------------------------------- #
async def _issue_token(user, redis: FakeRedis, sender: RecordingSender) -> str:
    await password_reset_service.request_reset(FakeSession(user), redis, user.email)
    return _token_from(sender.sent[-1]["body"])


async def test_reset_sets_password_and_clears_flags(
    redis: FakeRedis, sender: RecordingSender
) -> None:
    user = make_user(must_reset_password=True)
    token = await _issue_token(user, redis, sender)
    await redis.set(auth_service._lockout_key(user.email), "4")
    await redis.set(auth_service._mfa_failures_key(user), "5")
    db = FakeSession(user)

    await password_reset_service.reset_password(db, redis, token, "N3w-password!")

    assert verify_password("N3w-password!", user.hashed_password)
    assert user.must_reset_password is False
    assert db.commits == 1
    assert "auth.password_reset" in db.actions()
    assert await redis.get(auth_service._lockout_key(user.email)) is None
    assert await redis.get(auth_service._mfa_failures_key(user)) is None


async def test_reset_link_works_only_once(redis: FakeRedis, sender: RecordingSender) -> None:
    user = make_user()
    token = await _issue_token(user, redis, sender)
    await password_reset_service.reset_password(FakeSession(user), redis, token, "First-pass1")

    with pytest.raises(AuthError) as exc:
        await password_reset_service.reset_password(
            FakeSession(user), redis, token, "Second-pass2"
        )
    assert exc.value.code == "INVALID_RESET_TOKEN"
    assert verify_password("First-pass1", user.hashed_password)


async def test_any_password_change_invalidates_outstanding_links(
    redis: FakeRedis, sender: RecordingSender
) -> None:
    user = make_user()
    token = await _issue_token(user, redis, sender)
    user.hashed_password = hash_password("Changed-elsewhere1")

    with pytest.raises(AuthError):
        await password_reset_service.reset_password(
            FakeSession(user), redis, token, "Attacker-pass1"
        )


async def test_expired_link_is_rejected(redis: FakeRedis) -> None:
    user = make_user()
    expired = _create_token(
        str(user.id),
        "password_reset",
        timedelta(seconds=-1),
        {"pwf": password_reset_service.password_fingerprint(user.hashed_password)},
    )
    with pytest.raises(AuthError) as exc:
        await password_reset_service.reset_password(
            FakeSession(user), redis, expired, "N3w-password!"
        )
    assert exc.value.code == "INVALID_RESET_TOKEN"


@pytest.mark.parametrize("kind", ["access", "forged", "garbage"])
async def test_other_tokens_cannot_reset(redis: FakeRedis, kind: str) -> None:
    user = make_user()
    original = user.hashed_password
    if kind == "access":
        token = create_access_token(str(user.id))
    elif kind == "forged":
        token = jwt.encode(
            {"sub": str(user.id), "type": "password_reset", "pwf": "x" * 16},
            "not-the-secret-key-but-long-enough-for-hs256",
            algorithm="HS256",
        )
    else:
        token = "not-a-token"

    with pytest.raises(AuthError):
        await password_reset_service.reset_password(
            FakeSession(user), redis, token, "N3w-password!"
        )
    assert user.hashed_password == original


async def test_deactivated_user_cannot_use_a_link(
    redis: FakeRedis, sender: RecordingSender
) -> None:
    user = make_user()
    token = await _issue_token(user, redis, sender)
    user.is_active = False

    with pytest.raises(AuthError):
        await password_reset_service.reset_password(
            FakeSession(user), redis, token, "N3w-password!"
        )


async def test_demo_account_reset_is_refused(
    redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    demo = make_user(email="agent@insureco.com")
    token = password_reset_service.build_reset_token(demo)
    monkeypatch.setattr(settings, "DEMO_MODE_ENABLED", True)

    with pytest.raises(AppError) as exc:
        await password_reset_service.reset_password(
            FakeSession(demo), redis, token, "N3w-password!"
        )
    assert exc.value.code == "DEMO_ACCOUNT_LOCKED"


def test_reset_token_is_not_an_api_token() -> None:
    """``get_current_user`` only accepts ``access`` tokens."""
    token = password_reset_service.build_reset_token(make_user())
    assert decode_token(token)["type"] != "access"
