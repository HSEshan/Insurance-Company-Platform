"""Edge cases of ``auth_service``: login audit rows, the 2FA challenge token, resend,
registration, password change and refresh-token rejection.

No database or Redis: a tiny session fake answers ``scalar`` with a fixed user and
records commits, and ``audit_service.record`` is captured instead of writing rows.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import jwt
import pytest

from app.core.config import settings
from app.core.exceptions import AppError, AuthError, ConflictError
from app.core.security import (
    _create_token,
    create_access_token,
    create_mfa_token,
    create_refresh_token,
    decode_token,
    verify_password,
)
from app.models.enums import MfaMethod, UserRole
from app.models.user import User
from app.schemas.auth import RegisterRequest
from app.schemas.mfa import CodeDispatch
from app.schemas.user import ChangePasswordRequest
from app.services import audit_service, auth_service, mfa_service
from tests.test_mfa import FakeRedis, make_user


class Session:
    """Answers every ``scalar`` with ``user`` and counts the writes."""

    def __init__(self, user: User | None = None) -> None:
        self.user = user
        self.added: list[Any] = []
        self.commits = 0
        self.flushes = 0

    async def scalar(self, _stmt: Any) -> Any:
        return self.user

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushes += 1
        for obj in self.added:
            if isinstance(obj, User):
                obj.id = obj.id or uuid.uuid4()
                obj.is_active = True if obj.is_active is None else obj.is_active
                obj.must_reset_password = bool(obj.must_reset_password)
                obj.created_at = obj.created_at or datetime.now(UTC)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, _obj: Any) -> None:
        return None


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def _record(_db: Any, **kwargs: Any) -> None:
        rows.append(kwargs)

    monkeypatch.setattr(audit_service, "record", _record)
    return rows


@pytest.fixture
def redis() -> FakeRedis:
    return FakeRedis()


def _dispatch(channel: str, destination: str) -> CodeDispatch:
    return CodeDispatch(
        channel=channel,  # type: ignore[arg-type]
        destination=destination,
        expires_in_seconds=600,
        resend_after_seconds=60,
    )


def _mfa_user(**overrides: Any) -> User:
    fields: dict[str, Any] = {"mfa_method": MfaMethod.email}
    fields.update(overrides)
    return make_user(**fields)


# --------------------------------------------------------------------------- #
# Password step                                                                #
# --------------------------------------------------------------------------- #
async def test_login_succeeds_without_mfa_and_clears_the_lockout_counter(
    redis: FakeRedis, audits: list[dict[str, Any]]
) -> None:
    user = make_user()
    db = Session(user)
    redis.store[auth_service._lockout_key(user.email)] = "2"

    result = await auth_service.authenticate(db, redis, user.email, "Passw0rd!")

    assert result.mfa_required is False
    assert result.user is not None and result.user.id == user.id
    assert result.tokens is not None
    assert decode_token(result.tokens.access_token)["role"] == "customer"
    assert user.last_login is not None
    assert auth_service._lockout_key(user.email) not in redis.store
    assert db.commits == 1
    assert [a["action"] for a in audits] == ["auth.login_success"]
    # No second factor was used, so the audit row doesn't claim one.
    assert audits[0]["new_value"] == {"email": user.email}


async def test_lockout_key_is_case_insensitive() -> None:
    assert auth_service._lockout_key("Pat@Example.COM") == "login:attempts:pat@example.com"


async def test_locked_account_is_refused_before_the_password_is_checked(
    redis: FakeRedis, audits: list[dict[str, Any]]
) -> None:
    user = make_user()
    redis.store[auth_service._lockout_key(user.email)] = str(settings.MAX_LOGIN_ATTEMPTS)

    with pytest.raises(AuthError) as exc:
        await auth_service.authenticate(Session(user), redis, user.email, "Passw0rd!")

    assert exc.value.code == "ACCOUNT_LOCKED"
    assert exc.value.status_code == 429
    assert audits == []


async def test_unknown_email_counts_a_failure_and_audits_anonymously(
    redis: FakeRedis, audits: list[dict[str, Any]]
) -> None:
    with pytest.raises(AuthError) as exc:
        await auth_service.authenticate(Session(None), redis, "Ghost@Example.com", "x")

    assert exc.value.code == "INVALID_CREDENTIALS"
    key = auth_service._lockout_key("ghost@example.com")
    assert redis.store[key] == "1"
    assert redis.ttls[key] == settings.LOGIN_LOCKOUT_MINUTES * 60
    (row,) = audits
    assert row["action"] == "auth.login_failed"
    assert row["entity_id"] == audit_service.ANONYMOUS_ENTITY_ID
    assert row["actor_role"] is None
    assert row["new_value"] == {"email": "ghost@example.com"}
    assert row["commit"] is True


async def test_second_failure_does_not_extend_the_lockout_window(
    redis: FakeRedis, audits: list[dict[str, Any]]
) -> None:
    user = make_user()
    key = auth_service._lockout_key(user.email)
    for _ in range(2):
        with pytest.raises(AuthError):
            await auth_service.authenticate(Session(user), redis, user.email, "wrong")
    assert redis.store[key] == "2"
    # Only the first failure sets the TTL; a later one leaves it to run out.
    redis.ttls[key] = 5
    with pytest.raises(AuthError):
        await auth_service.authenticate(Session(user), redis, user.email, "wrong")
    assert redis.ttls[key] == 5
    assert all(a["actor_role"] == UserRole.customer for a in audits)
    assert all(a["entity_id"] == user.id for a in audits)


async def test_deactivated_user_with_right_password_is_audited_and_refused(
    redis: FakeRedis, audits: list[dict[str, Any]]
) -> None:
    user = make_user(is_active=False)

    with pytest.raises(AuthError) as exc:
        await auth_service.authenticate(Session(user), redis, "PAT@example.com", "Passw0rd!")

    assert exc.value.code == "ACCOUNT_DEACTIVATED"
    assert exc.value.status_code == 403
    (row,) = audits
    assert row["action"] == "auth.login_failed"
    assert row["entity_id"] == user.id
    assert row["actor"] is user
    assert row["new_value"] == {"email": "pat@example.com", "reason": "deactivated"}
    assert row["commit"] is True
    # The right password isn't counted towards the lockout.
    assert auth_service._lockout_key(user.email) not in redis.store


async def test_deactivated_user_with_wrong_password_gets_the_generic_error(
    redis: FakeRedis, audits: list[dict[str, Any]]
) -> None:
    user = make_user(is_active=False)
    with pytest.raises(AuthError) as exc:
        await auth_service.authenticate(Session(user), redis, user.email, "nope")
    # Doesn't reveal that the account exists but is deactivated.
    assert exc.value.code == "INVALID_CREDENTIALS"
    assert "reason" not in audits[0]["new_value"]


async def test_mfa_user_gets_a_challenge_and_keeps_the_lockout_counter(
    redis: FakeRedis, audits: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _mfa_user()
    sent: list[User] = []
    dispatch = _dispatch("email", "p**@example.com")

    async def _send(_redis: Any, u: User) -> CodeDispatch:
        sent.append(u)
        return dispatch

    monkeypatch.setattr(mfa_service, "send_login_code", _send)
    redis.store[auth_service._lockout_key(user.email)] = "1"

    result = await auth_service.authenticate(Session(user), redis, user.email, "Passw0rd!")

    assert result.mfa_required is True
    assert result.tokens is None and result.user is None
    challenge = result.challenge
    assert challenge is not None
    assert challenge.method == MfaMethod.email
    assert challenge.destination == "p**@example.com"
    assert challenge.expires_in_seconds == settings.MFA_CHALLENGE_TTL_MINUTES * 60
    assert challenge.dispatch == dispatch
    payload = decode_token(challenge.mfa_token)
    assert payload["type"] == "mfa" and payload["sub"] == str(user.id)
    assert payload["method"] == "email"
    assert sent == [user]
    # Not cleared until the second factor passes.
    assert redis.store[auth_service._lockout_key(user.email)] == "1"
    assert audits == []


async def test_challenge_tolerates_a_code_sent_moments_ago(
    redis: FakeRedis, audits: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _cooldown(_redis: Any, _u: User) -> CodeDispatch:
        raise AppError("Wait.", code="CODE_RECENTLY_SENT", status_code=429)

    monkeypatch.setattr(mfa_service, "send_login_code", _cooldown)
    user = _mfa_user(mfa_method=MfaMethod.sms)
    result = await auth_service.authenticate(Session(user), redis, user.email, "Passw0rd!")
    assert result.challenge is not None
    assert result.challenge.dispatch is None
    assert result.challenge.destination == "***-***-4567"


async def test_challenge_fails_when_the_code_cannot_be_delivered(
    redis: FakeRedis, audits: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _down(_redis: Any, _u: User) -> CodeDispatch:
        raise AppError("Down.", code="DELIVERY_FAILED", status_code=503)

    monkeypatch.setattr(mfa_service, "send_login_code", _down)
    user = _mfa_user()
    with pytest.raises(AppError) as exc:
        await auth_service.authenticate(Session(user), redis, user.email, "Passw0rd!")
    assert exc.value.code == "DELIVERY_FAILED"


@pytest.mark.parametrize(
    ("method", "phone", "expected"),
    [
        (MfaMethod.email, "+15551234567", "p**@example.com"),
        (MfaMethod.sms, "+15551234567", "***-***-4567"),
        (MfaMethod.sms, None, None),
        (MfaMethod.totp, "+15551234567", None),
    ],
)
def test_challenge_destination(
    method: MfaMethod, phone: str | None, expected: str | None
) -> None:
    user = _mfa_user(mfa_method=method, phone=phone)
    assert auth_service._challenge_destination(user) == expected


# --------------------------------------------------------------------------- #
# The mfa_token                                                                #
# --------------------------------------------------------------------------- #
async def _token_error(db: Session, redis: FakeRedis, token: str) -> AuthError:
    with pytest.raises(AuthError) as exc:
        await auth_service.complete_mfa_challenge(db, redis, token, "123456")
    return exc.value


async def test_garbage_or_expired_mfa_token_is_rejected(redis: FakeRedis) -> None:
    user = _mfa_user()
    err = await _token_error(Session(user), redis, "not-a-jwt")
    assert err.code == "MFA_TOKEN_INVALID"
    assert "expired" in err.message

    expired = _create_token(str(user.id), "mfa", timedelta(seconds=-5))
    err = await _token_error(Session(user), redis, expired)
    assert err.code == "MFA_TOKEN_INVALID"


@pytest.mark.parametrize("factory", [create_access_token, create_refresh_token])
async def test_access_or_refresh_token_cannot_stand_in_for_an_mfa_token(
    redis: FakeRedis, factory: Any
) -> None:
    user = _mfa_user()
    err = await _token_error(Session(user), redis, factory(str(user.id)))
    assert err.code == "MFA_TOKEN_INVALID"
    assert err.message == "Invalid sign-in session."


async def test_mfa_token_without_jti_is_rejected(redis: FakeRedis) -> None:
    user = _mfa_user()
    token = jwt.encode(
        {
            "sub": str(user.id),
            "type": "mfa",
            "exp": datetime.now(UTC) + timedelta(minutes=5),
        },
        settings.SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    err = await _token_error(Session(user), redis, token)
    assert err.code == "MFA_TOKEN_INVALID"


async def test_used_mfa_token_is_rejected_before_the_user_is_loaded(
    redis: FakeRedis,
) -> None:
    user = _mfa_user()
    token = create_mfa_token(str(user.id), {"method": "email"})
    redis.store[auth_service._used_key(decode_token(token)["jti"])] = "1"

    class _NoLookup(Session):
        async def scalar(self, _stmt: Any) -> Any:
            raise AssertionError("user lookup should not happen")

    err = await _token_error(_NoLookup(user), redis, token)
    assert err.code == "MFA_TOKEN_INVALID"
    assert "already used" in err.message


@pytest.mark.parametrize("sub", ["not-a-uuid", None, ""])
async def test_mfa_token_with_a_bad_subject_is_rejected(
    redis: FakeRedis, sub: str | None
) -> None:
    token = jwt.encode(
        {
            "sub": sub,
            "type": "mfa",
            "jti": "j1",
            "exp": datetime.now(UTC) + timedelta(minutes=5),
        },
        settings.SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    err = await _token_error(Session(_mfa_user()), redis, token)
    assert err.code == "MFA_TOKEN_INVALID"


@pytest.mark.parametrize(
    "user",
    [None, "inactive", "mfa_off"],
)
async def test_mfa_token_for_a_missing_inactive_or_non_mfa_user_is_rejected(
    redis: FakeRedis, user: str | None
) -> None:
    target = None
    if user == "inactive":
        target = _mfa_user(is_active=False)
    elif user == "mfa_off":
        target = make_user(mfa_method=None)
    token = create_mfa_token(str(uuid.uuid4()), {"method": "email"})
    err = await _token_error(Session(target), redis, token)
    assert err.code == "MFA_TOKEN_INVALID"


# --------------------------------------------------------------------------- #
# Completing the challenge                                                     #
# --------------------------------------------------------------------------- #
@pytest.fixture
def verify(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"result": "email", "calls": 0}

    async def _verify(_redis: Any, user: User, code: str) -> str:
        state["calls"] += 1
        if state["result"] is None:
            raise AuthError("Wrong code.", code="INVALID_CODE")
        if state["result"] == "recovery":
            user.mfa_recovery_codes = ["a", "b"]
        return str(state["result"])

    monkeypatch.setattr(mfa_service, "verify_second_factor", _verify)
    return state


async def test_password_lockout_also_blocks_the_second_factor(
    redis: FakeRedis, audits: list[dict[str, Any]], verify: dict[str, Any]
) -> None:
    user = _mfa_user()
    redis.store[auth_service._lockout_key(user.email)] = str(settings.MAX_LOGIN_ATTEMPTS)
    token = create_mfa_token(str(user.id), {"method": "email"})
    with pytest.raises(AuthError) as exc:
        await auth_service.complete_mfa_challenge(Session(user), redis, token, "1")
    assert exc.value.code == "ACCOUNT_LOCKED"
    assert verify["calls"] == 0


async def test_per_challenge_attempt_cap(
    redis: FakeRedis,
    audits: list[dict[str, Any]],
    verify: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "MAX_LOGIN_ATTEMPTS", 100)
    monkeypatch.setattr(settings, "MFA_MAX_FAILED_ATTEMPTS", 100)
    user = _mfa_user()
    token = create_mfa_token(str(user.id), {"method": "email"})
    jti = decode_token(token)["jti"]
    verify["result"] = None
    for _ in range(settings.OTP_MAX_ATTEMPTS):
        with pytest.raises(AuthError) as exc:
            await auth_service.complete_mfa_challenge(Session(user), redis, token, "1")
        assert exc.value.code == "INVALID_CODE"
    attempts_key = f"mfa:challenge:{jti}:attempts"
    assert redis.ttls[attempts_key] == settings.MFA_CHALLENGE_TTL_MINUTES * 60
    assert [a["action"] for a in audits] == ["auth.mfa_failed"] * settings.OTP_MAX_ATTEMPTS
    assert audits[0]["new_value"] == {"method": "email"}
    assert audits[0]["commit"] is True

    # Over the cap: refused without even checking the (now correct) code.
    verify["result"] = "email"
    calls = verify["calls"]
    with pytest.raises(AuthError) as exc:
        await auth_service.complete_mfa_challenge(Session(user), redis, token, "1")
    assert exc.value.code == "MFA_ATTEMPTS_EXCEEDED"
    assert exc.value.status_code == 429
    assert verify["calls"] == calls


async def test_successful_challenge_is_single_use_and_audits_the_factor(
    redis: FakeRedis, audits: list[dict[str, Any]], verify: dict[str, Any]
) -> None:
    user = _mfa_user()
    db = Session(user)
    token = create_mfa_token(str(user.id), {"method": "email"})
    jti = decode_token(token)["jti"]
    redis.store[auth_service._lockout_key(user.email)] = "2"

    result = await auth_service.complete_mfa_challenge(db, redis, token, "123456")

    assert result.tokens is not None and result.user is not None
    assert redis.store[auth_service._used_key(jti)] == "1"
    assert redis.ttls[auth_service._used_key(jti)] == settings.MFA_CHALLENGE_TTL_MINUTES * 60
    assert auth_service._lockout_key(user.email) not in redis.store
    assert f"mfa:challenge:{jti}:attempts" not in redis.store
    assert [a["action"] for a in audits] == ["auth.login_success"]
    assert audits[0]["new_value"] == {"email": user.email, "mfa": "email"}

    # Replaying the same token is refused.
    with pytest.raises(AuthError) as exc:
        await auth_service.complete_mfa_challenge(db, redis, token, "123456")
    assert exc.value.code == "MFA_TOKEN_INVALID"


async def test_recovery_code_sign_in_is_audited_with_the_remaining_count(
    redis: FakeRedis, audits: list[dict[str, Any]], verify: dict[str, Any]
) -> None:
    verify["result"] = "recovery"
    user = _mfa_user(mfa_method=MfaMethod.totp)
    token = create_mfa_token(str(user.id), {"method": "totp"})

    await auth_service.complete_mfa_challenge(Session(user), redis, token, "aaaaa-bbbbb")

    assert [a["action"] for a in audits] == [
        "auth.mfa_recovery_code_used",
        "auth.login_success",
    ]
    assert audits[0]["new_value"] == {"remaining": 2}
    assert audits[1]["new_value"]["mfa"] == "recovery"


# --------------------------------------------------------------------------- #
# Resend                                                                       #
# --------------------------------------------------------------------------- #
async def test_resend_returns_the_new_dispatch(
    redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatch = _dispatch("sms", "***-***-4567")

    async def _send(_redis: Any, _u: User) -> CodeDispatch:
        return dispatch

    monkeypatch.setattr(mfa_service, "send_login_code", _send)
    user = _mfa_user(mfa_method=MfaMethod.sms)
    token = create_mfa_token(str(user.id), {"method": "sms"})
    assert await auth_service.resend_mfa_code(Session(user), redis, token) == dispatch


async def test_resend_for_totp_has_nothing_to_send(redis: FakeRedis) -> None:
    user = _mfa_user(mfa_method=MfaMethod.totp)
    token = create_mfa_token(str(user.id), {"method": "totp"})
    with pytest.raises(AppError) as exc:
        await auth_service.resend_mfa_code(Session(user), redis, token)
    assert exc.value.code == "NOTHING_TO_RESEND"
    assert exc.value.status_code == 400


async def test_resend_rejects_a_used_or_wrong_type_token(redis: FakeRedis) -> None:
    user = _mfa_user()
    with pytest.raises(AuthError) as exc:
        await auth_service.resend_mfa_code(
            Session(user), redis, create_access_token(str(user.id))
        )
    assert exc.value.code == "MFA_TOKEN_INVALID"

    token = create_mfa_token(str(user.id), {"method": "email"})
    redis.store[auth_service._used_key(decode_token(token)["jti"])] = "1"
    with pytest.raises(AuthError) as exc:
        await auth_service.resend_mfa_code(Session(user), redis, token)
    assert exc.value.code == "MFA_TOKEN_INVALID"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="BUG (low): resend_mfa_code doesn't check _ensure_mfa_not_locked, so a "
    "user whose two-factor sign-in is locked can keep having email/SMS codes sent "
    "(one per cooldown) even though authenticate() deliberately refuses to send "
    "one while locked and any code would be rejected anyway.",
)
async def test_resend_is_refused_while_two_factor_is_locked(
    redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[User] = []

    async def _send(_redis: Any, u: User) -> CodeDispatch:
        sent.append(u)
        return _dispatch("email", "x")

    monkeypatch.setattr(mfa_service, "send_login_code", _send)
    user = _mfa_user()
    redis.store[auth_service._mfa_failures_key(user)] = str(settings.MFA_MAX_FAILED_ATTEMPTS)
    token = create_mfa_token(str(user.id), {"method": "email"})
    try:
        await auth_service.resend_mfa_code(Session(user), redis, token)
    except AuthError as exc:
        assert exc.code == "MFA_LOCKED"
    assert sent == []


# --------------------------------------------------------------------------- #
# Registration, password change, refresh                                       #
# --------------------------------------------------------------------------- #
def _register_payload(**overrides: Any) -> RegisterRequest:
    fields: dict[str, Any] = {
        "email": "new@example.com",
        "password": "Sup3r-Secret!",
        "first_name": "New",
        "last_name": "Person",
        "phone": "+15550001111",
        "date_of_birth": date(1990, 1, 1),
    }
    fields.update(overrides)
    return RegisterRequest(**fields)


async def test_register_creates_a_customer_and_signs_them_in(
    audits: list[dict[str, Any]],
) -> None:
    db = Session(None)
    result = await auth_service.register_customer(db, _register_payload())

    (user,) = db.added
    assert user.role == UserRole.customer
    assert user.customer is not None
    assert user.customer.date_of_birth == date(1990, 1, 1)
    assert verify_password("Sup3r-Secret!", user.hashed_password)
    assert db.flushes == 1 and db.commits == 1
    assert result.user.email == "new@example.com"
    assert decode_token(result.tokens.access_token)["sub"] == str(user.id)
    (row,) = audits
    assert row["action"] == "auth.register"
    assert row["new_value"] == {"email": "new@example.com", "role": "customer"}


async def test_register_refuses_a_taken_email(audits: list[dict[str, Any]]) -> None:
    db = Session(make_user(email="new@example.com"))
    with pytest.raises(ConflictError) as exc:
        await auth_service.register_customer(db, _register_payload())
    assert exc.value.code == "EMAIL_TAKEN"
    assert db.added == [] and audits == []


async def test_change_password_rotates_tokens_and_clears_the_reset_flag(
    audits: list[dict[str, Any]],
) -> None:
    user = make_user(must_reset_password=True)
    old = auth_service._build_token_pair(user)
    db = Session(user)

    result = await auth_service.change_password(
        db,
        user,
        ChangePasswordRequest(current_password="Passw0rd!", new_password="N3w-Passw0rd!"),
    )

    assert verify_password("N3w-Passw0rd!", user.hashed_password)
    assert user.must_reset_password is False
    assert db.commits == 1
    assert (
        decode_token(result.tokens.access_token)["pwf"]
        != decode_token(old.access_token)["pwf"]
    )
    assert audits[0]["action"] == "auth.password_changed"


@pytest.mark.parametrize(
    ("current", "new", "code"),
    [
        ("wrong", "N3w-Passw0rd!", "INVALID_CREDENTIALS"),
        ("Passw0rd!", "Passw0rd!", "PASSWORD_UNCHANGED"),
    ],
)
async def test_change_password_rejections(
    audits: list[dict[str, Any]], current: str, new: str, code: str
) -> None:
    user = make_user()
    before = user.hashed_password
    with pytest.raises(AuthError) as exc:
        await auth_service.change_password(
            Session(user),
            user,
            ChangePasswordRequest(current_password=current, new_password=new),
        )
    assert exc.value.code == code
    assert user.hashed_password == before
    assert audits == []


async def test_refresh_rejects_garbage_wrong_type_bad_subject_and_inactive_user(
    redis: FakeRedis,
) -> None:
    user = make_user()

    async def _code(db: Session, token: str) -> str:
        with pytest.raises(AuthError) as exc:
            await auth_service.refresh_tokens(db, redis, token)  # type: ignore[arg-type]
        return exc.value.code

    assert await _code(Session(user), "not-a-jwt") == "INVALID_REFRESH"
    assert await _code(Session(user), create_access_token(str(user.id))) == "INVALID_REFRESH"
    assert await _code(Session(user), create_refresh_token("nope")) == "INVALID_REFRESH"
    assert await _code(Session(None), create_refresh_token(str(user.id))) == "INVALID_REFRESH"
    inactive = make_user(is_active=False)
    assert (
        await _code(Session(inactive), auth_service._build_token_pair(inactive).refresh_token)
        == "INVALID_REFRESH"
    )
