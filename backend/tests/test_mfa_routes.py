"""MFA and contact-verification endpoints over HTTP.

The routes run against the real ``mfa_service``/``verification_service``/
``auth_service`` code: the signed-in user comes from a dependency override, the
database is a ``MemoryDB`` and Redis is the in-memory ``FakeRedis`` from
``test_mfa``. Simulated delivery echoes codes, so each flow can be finished
end to end without reading Redis internals.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pyotp
import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.core.redis_client import get_redis
from app.core.security import create_access_token, create_mfa_token, encrypt_pii
from app.main import app
from app.models.audit import AuditLog
from app.models.enums import MfaMethod
from app.models.user import User
from app.services import mfa_service, notification_service
from tests.memory_db import MemoryDB
from tests.test_mfa import FakeRedis, make_user

AUTH = f"{settings.API_V1_PREFIX}/auth"
PASSWORD = "Passw0rd!"


class Harness:
    def __init__(self, user: User) -> None:
        self.user = user
        self.db = MemoryDB(user)
        self.redis = FakeRedis()
        self.queued: list[uuid.UUID] = []

    def actions(self) -> list[str]:
        return [row.action for row in self.db.rows(AuditLog)]


@pytest.fixture(autouse=True)
def _expose_simulated_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OTP_EXPOSE_SIMULATED_CODES", True)


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    harness = Harness(make_user())

    async def _db():
        yield harness.db

    async def _redis():
        return harness.redis

    monkeypatch.setattr(notification_service, "queue_email", harness.queued.append)
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_redis] = _redis
    app.dependency_overrides[get_current_user] = lambda: harness.user
    yield harness
    app.dependency_overrides.clear()


@pytest.fixture
def client(h: Harness) -> TestClient:
    return TestClient(app)


def _error(res) -> str:
    body = res.json()
    assert body["success"] is False
    return body["error"]["code"]


# --------------------------------------------------------------------------- #
# Security status                                                              #
# --------------------------------------------------------------------------- #
def test_security_status_reflects_the_user(client: TestClient, h: Harness) -> None:
    h.user.email_verified_at = datetime.now(UTC)
    res = client.get(f"{AUTH}/security")
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["email"] == h.user.email
    assert data["email_verified"] is True
    assert data["phone_verified"] is False
    assert data["mfa_enabled"] is False
    assert data["available_methods"] == ["totp", "email"]
    assert data["mfa_locked_reason"] is None


def test_security_status_requires_a_token() -> None:
    res = TestClient(app).get(f"{AUTH}/security")
    assert res.status_code == 401
    assert res.json()["success"] is False


# --------------------------------------------------------------------------- #
# Email verification                                                           #
# --------------------------------------------------------------------------- #
def test_email_verification_roundtrip(client: TestClient, h: Harness) -> None:
    sent = client.post(f"{AUTH}/verify/email/send")
    assert sent.status_code == 200, sent.text
    dispatch = sent.json()["data"]
    assert dispatch["channel"] == "email"
    assert dispatch["destination"] == "p**@example.com"
    assert dispatch["simulated"] is True

    res = client.post(
        f"{AUTH}/verify/email/confirm", json={"code": dispatch["simulated_code"]}
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["email_verified"] is True
    assert h.user.email_verified_at is not None
    assert h.actions() == ["user.email_verified"]
    assert h.db.commits == 1


def test_email_send_when_already_verified_is_409(client: TestClient, h: Harness) -> None:
    h.user.email_verified_at = datetime.now(UTC)
    res = client.post(f"{AUTH}/verify/email/send")
    assert res.status_code == 409
    assert _error(res) == "ALREADY_VERIFIED"


def test_email_confirm_with_wrong_code_is_rejected(client: TestClient, h: Harness) -> None:
    client.post(f"{AUTH}/verify/email/send")
    res = client.post(f"{AUTH}/verify/email/confirm", json={"code": "000000"})
    assert res.status_code == 400
    assert h.user.email_verified_at is None
    assert h.db.commits == 0


def test_email_confirm_after_address_change_is_rejected(
    client: TestClient, h: Harness
) -> None:
    code = client.post(f"{AUTH}/verify/email/send").json()["data"]["simulated_code"]
    h.user.email = "someone-else@example.com"
    res = client.post(f"{AUTH}/verify/email/confirm", json={"code": code})
    assert res.status_code == 400
    assert _error(res) == "CODE_EXPIRED"
    assert h.user.email_verified_at is None


def test_email_confirm_validates_code_length(client: TestClient) -> None:
    res = client.post(f"{AUTH}/verify/email/confirm", json={"code": "1"})
    assert res.status_code == 422


def test_code_send_is_rate_limited_per_user(
    client: TestClient, h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without the resend cooldown only the per-user CODE_SEND limit applies.
    monkeypatch.setattr(settings, "OTP_RESEND_COOLDOWN_SECONDS", 0)
    statuses = [client.post(f"{AUTH}/verify/email/send").status_code for _ in range(6)]
    assert statuses[-1] == 429
    assert statuses[0] == 200


# --------------------------------------------------------------------------- #
# Phone verification                                                           #
# --------------------------------------------------------------------------- #
def test_phone_verification_of_a_new_number(client: TestClient, h: Harness) -> None:
    sent = client.post(f"{AUTH}/verify/phone/send", json={"phone": "(555) 987-6543"})
    assert sent.status_code == 200, sent.text
    dispatch = sent.json()["data"]
    assert dispatch["channel"] == "sms"
    assert dispatch["destination"] == "***-***-6543"
    # Nothing changes until the code is confirmed.
    assert h.user.phone == "+15551234567"

    res = client.post(
        f"{AUTH}/verify/phone/confirm", json={"code": dispatch["simulated_code"]}
    )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["phone"] == "+15559876543"
    assert data["phone_verified"] is True
    assert "sms" in data["available_methods"]
    audit = h.db.rows(AuditLog)[0]
    assert audit.action == "user.phone_verified"
    assert audit.old_value == {"phone": "***-***-4567"}
    assert audit.new_value == {"phone": "***-***-6543"}


def test_phone_send_defaults_to_profile_number(client: TestClient, h: Harness) -> None:
    res = client.post(f"{AUTH}/verify/phone/send", json={})
    assert res.status_code == 200, res.text
    assert res.json()["data"]["destination"] == "***-***-4567"


def test_phone_confirm_without_previous_number_has_no_old_value(
    client: TestClient, h: Harness
) -> None:
    h.user.phone = None
    code = client.post(
        f"{AUTH}/verify/phone/send", json={"phone": "+44 20 7946 0958"}
    ).json()["data"]["simulated_code"]
    res = client.post(f"{AUTH}/verify/phone/confirm", json={"code": code})
    assert res.status_code == 200, res.text
    assert h.user.phone == "+442079460958"
    assert h.db.rows(AuditLog)[0].old_value is None


def test_phone_send_without_any_number_is_422(client: TestClient, h: Harness) -> None:
    h.user.phone = None
    res = client.post(f"{AUTH}/verify/phone/send", json={})
    assert res.status_code == 422
    assert _error(res) == "PHONE_REQUIRED"


def test_phone_send_rejects_invalid_number(client: TestClient) -> None:
    res = client.post(f"{AUTH}/verify/phone/send", json={"phone": "12345"})
    assert res.status_code == 422
    assert _error(res) == "INVALID_PHONE"


def test_phone_send_for_verified_number_is_409(client: TestClient, h: Harness) -> None:
    h.user.phone_verified_at = datetime.now(UTC)
    res = client.post(f"{AUTH}/verify/phone/send", json={"phone": "555-123-4567"})
    assert res.status_code == 409
    assert _error(res) == "ALREADY_VERIFIED"


def test_phone_change_blocked_while_sms_is_second_factor(
    client: TestClient, h: Harness
) -> None:
    h.user.phone_verified_at = datetime.now(UTC)
    h.user.mfa_method = MfaMethod.sms
    res = client.post(f"{AUTH}/verify/phone/send", json={"phone": "5559876543"})
    assert res.status_code == 409
    assert _error(res) == "PHONE_USED_FOR_MFA"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "BUG (verification_service.confirm_phone): the PHONE_USED_FOR_MFA guard only "
        "runs when the code is sent, so a code requested before SMS 2FA was turned "
        "on can still move the SMS second factor to a different number."
    ),
)
def test_phone_confirm_rechecks_sms_second_factor_guard(
    client: TestClient, h: Harness
) -> None:
    h.user.phone_verified_at = datetime.now(UTC)
    code = client.post(
        f"{AUTH}/verify/phone/send", json={"phone": "5559876543"}
    ).json()["data"]["simulated_code"]
    # SMS 2FA is switched on for the current number while that code is pending.
    h.user.mfa_method = MfaMethod.sms

    res = client.post(f"{AUTH}/verify/phone/confirm", json={"code": code})
    assert res.status_code == 409
    assert h.user.phone == "+15551234567"


# --------------------------------------------------------------------------- #
# Authenticator app                                                            #
# --------------------------------------------------------------------------- #
def test_totp_setup_and_confirm_over_http(client: TestClient, h: Harness) -> None:
    res = client.post(f"{AUTH}/mfa/totp/setup", json={"password": PASSWORD})
    assert res.status_code == 200, res.text
    setup = res.json()["data"]
    assert setup["otpauth_uri"].startswith("otpauth://totp/")
    assert setup["qr_code_data_uri"].startswith("data:image/svg+xml;base64,")
    assert setup["expires_in_seconds"] > 0
    assert h.user.mfa_method is None  # pending until confirmed

    code = pyotp.TOTP(setup["secret"]).now()
    res = client.post(f"{AUTH}/mfa/totp/confirm", json={"code": code})
    assert res.status_code == 200, res.text
    result = res.json()["data"]
    assert len(result["recovery_codes"]) == settings.MFA_RECOVERY_CODE_COUNT
    assert result["status"]["mfa_method"] == "totp"
    assert result["status"]["recovery_codes_remaining"] == settings.MFA_RECOVERY_CODE_COUNT
    assert h.user.totp_secret_encrypted
    assert h.actions() == ["auth.mfa_enabled"]
    assert len(h.queued) == 1  # "2FA is on" email queued after commit
    assert not any(k.startswith("mfa:totp_pending:") for k in h.redis.store)


def test_totp_setup_with_wrong_password_is_403(client: TestClient, h: Harness) -> None:
    res = client.post(f"{AUTH}/mfa/totp/setup", json={"password": "nope"})
    assert res.status_code == 403
    assert _error(res) == "INVALID_CREDENTIALS"
    assert h.redis.store == {}


def test_totp_setup_blocked_for_shared_demo_account(
    client: TestClient, h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DEMO_MODE_ENABLED", True)
    h.user.email = next(iter(mfa_service.SHARED_DEMO_EMAILS))
    res = client.post(f"{AUTH}/mfa/totp/setup", json={"password": PASSWORD})
    assert res.status_code == 403
    assert _error(res) == "DEMO_ACCOUNT_MFA_LOCKED"
    status = client.get(f"{AUTH}/security").json()["data"]
    assert status["mfa_locked_reason"]


def test_totp_confirm_without_setup_is_expired(client: TestClient) -> None:
    res = client.post(f"{AUTH}/mfa/totp/confirm", json={"code": "123456"})
    assert res.status_code == 400
    assert _error(res) == "TOTP_SETUP_EXPIRED"


def test_totp_confirm_with_wrong_code_keeps_setup_pending(
    client: TestClient, h: Harness
) -> None:
    client.post(f"{AUTH}/mfa/totp/setup", json={"password": PASSWORD})
    res = client.post(f"{AUTH}/mfa/totp/confirm", json={"code": "abcdef"})
    assert res.status_code == 400
    assert _error(res) == "INVALID_CODE"
    assert h.user.mfa_method is None
    assert any(k.startswith("mfa:totp_pending:") for k in h.redis.store)


# --------------------------------------------------------------------------- #
# Email / SMS second factor, disable, recovery codes                           #
# --------------------------------------------------------------------------- #
def test_enable_email_second_factor(client: TestClient, h: Harness) -> None:
    h.user.email_verified_at = datetime.now(UTC)
    res = client.post(
        f"{AUTH}/mfa/enable", json={"method": "email", "password": PASSWORD}
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"]["mfa_method"] == "email"
    assert h.user.mfa_enabled_at is not None
    assert h.actions() == ["auth.mfa_enabled"]


def test_switching_from_totp_to_sms_is_a_method_change(
    client: TestClient, h: Harness
) -> None:
    h.user.phone_verified_at = datetime.now(UTC)
    h.user.mfa_method = MfaMethod.totp
    h.user.totp_secret_encrypted = encrypt_pii(pyotp.random_base32())
    res = client.post(f"{AUTH}/mfa/enable", json={"method": "sms", "password": PASSWORD})
    assert res.status_code == 200, res.text
    assert h.user.mfa_method == MfaMethod.sms
    assert h.user.totp_secret_encrypted is None
    audit = h.db.rows(AuditLog)[0]
    assert audit.action == "auth.mfa_method_changed"
    assert audit.old_value == {"mfa_method": "totp"}


@pytest.mark.parametrize("method", ["email", "sms"])
def test_enable_requires_verified_channel(
    client: TestClient, h: Harness, method: str
) -> None:
    res = client.post(f"{AUTH}/mfa/enable", json={"method": method, "password": PASSWORD})
    assert res.status_code == 409
    assert _error(res) == "CHANNEL_NOT_VERIFIED"
    assert h.user.mfa_method is None


def test_enable_rejects_totp_as_code_method(client: TestClient) -> None:
    res = client.post(f"{AUTH}/mfa/enable", json={"method": "totp", "password": PASSWORD})
    assert res.status_code == 422


def test_disable_turns_everything_off(client: TestClient, h: Harness) -> None:
    h.user.mfa_method = MfaMethod.email
    h.user.mfa_enabled_at = datetime.now(UTC)
    h.user.mfa_recovery_codes = ["x"]
    res = client.post(f"{AUTH}/mfa/disable", json={"password": PASSWORD})
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["mfa_enabled"] is False
    assert data["recovery_codes_remaining"] == 0
    assert h.user.mfa_recovery_codes is None
    assert h.actions() == ["auth.mfa_disabled"]
    assert len(h.queued) == 1


def test_disable_when_off_is_409(client: TestClient) -> None:
    res = client.post(f"{AUTH}/mfa/disable", json={"password": PASSWORD})
    assert res.status_code == 409
    assert _error(res) == "MFA_NOT_ENABLED"


def test_disable_with_wrong_password_keeps_mfa(client: TestClient, h: Harness) -> None:
    h.user.mfa_method = MfaMethod.email
    res = client.post(f"{AUTH}/mfa/disable", json={"password": "wrong"})
    assert res.status_code == 403
    assert h.user.mfa_method == MfaMethod.email


def test_regenerate_recovery_codes_replaces_old_ones(
    client: TestClient, h: Harness
) -> None:
    h.user.mfa_method = MfaMethod.email
    h.user.mfa_recovery_codes = [mfa_service.hash_recovery_code("aaaaa-aaaaa")]
    res = client.post(f"{AUTH}/mfa/recovery-codes", json={"password": PASSWORD})
    assert res.status_code == 200, res.text
    codes = res.json()["data"]["recovery_codes"]
    assert len(codes) == settings.MFA_RECOVERY_CODE_COUNT
    assert not mfa_service.consume_recovery_code(h.user, "aaaaa-aaaaa")
    assert mfa_service.consume_recovery_code(h.user, codes[0])
    assert h.actions() == ["auth.mfa_recovery_codes_regenerated"]


def test_regenerate_recovery_codes_requires_mfa(client: TestClient) -> None:
    res = client.post(f"{AUTH}/mfa/recovery-codes", json={"password": PASSWORD})
    assert res.status_code == 409
    assert _error(res) == "MFA_NOT_ENABLED"


# --------------------------------------------------------------------------- #
# Sign-in challenge                                                            #
# --------------------------------------------------------------------------- #
def _challenge(user: User) -> str:
    assert user.mfa_method is not None
    return create_mfa_token(str(user.id), {"method": user.mfa_method.value})


def test_verify_challenge_with_totp_signs_in(client: TestClient, h: Harness) -> None:
    secret = pyotp.random_base32()
    h.user.mfa_method = MfaMethod.totp
    h.user.totp_secret_encrypted = encrypt_pii(secret)
    token = _challenge(h.user)

    res = client.post(
        f"{AUTH}/mfa/verify", json={"mfa_token": token, "code": pyotp.TOTP(secret).now()}
    )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["user"]["email"] == h.user.email
    assert data["tokens"]["access_token"]
    assert h.actions() == ["auth.login_success"]
    assert h.db.rows(AuditLog)[0].new_value["mfa"] == "totp"

    # The challenge token is single-use.
    again = client.post(f"{AUTH}/mfa/verify", json={"mfa_token": token, "code": "123456"})
    assert again.status_code == 401
    assert _error(again) == "MFA_TOKEN_INVALID"


def test_verify_challenge_with_recovery_code(client: TestClient, h: Harness) -> None:
    h.user.mfa_method = MfaMethod.totp
    h.user.totp_secret_encrypted = encrypt_pii(pyotp.random_base32())
    h.user.mfa_recovery_codes = [
        mfa_service.hash_recovery_code("abcde-fghij"),
        mfa_service.hash_recovery_code("klmno-pqrst"),
    ]
    res = client.post(
        f"{AUTH}/mfa/verify", json={"mfa_token": _challenge(h.user), "code": "ABCDE-FGHIJ"}
    )
    assert res.status_code == 200, res.text
    assert h.actions() == ["auth.mfa_recovery_code_used", "auth.login_success"]
    assert h.db.rows(AuditLog)[0].new_value == {"remaining": 1}


def test_verify_challenge_with_wrong_code_records_failure(
    client: TestClient, h: Harness
) -> None:
    h.user.mfa_method = MfaMethod.totp
    h.user.totp_secret_encrypted = encrypt_pii(pyotp.random_base32())
    res = client.post(
        f"{AUTH}/mfa/verify", json={"mfa_token": _challenge(h.user), "code": "abcde-fghij"}
    )
    assert res.status_code == 400
    assert _error(res) == "INVALID_CODE"
    assert h.actions() == ["auth.mfa_failed"]
    assert h.db.commits == 1


def test_verify_challenge_rejects_access_token(client: TestClient, h: Harness) -> None:
    h.user.mfa_method = MfaMethod.totp
    token = create_access_token(str(h.user.id), {"role": h.user.role.value})
    res = client.post(f"{AUTH}/mfa/verify", json={"mfa_token": token, "code": "123456"})
    assert res.status_code == 401
    assert _error(res) == "MFA_TOKEN_INVALID"


def test_verify_challenge_rejects_garbage_token(client: TestClient) -> None:
    res = client.post(
        f"{AUTH}/mfa/verify", json={"mfa_token": "not-a-jwt", "code": "123456"}
    )
    assert res.status_code == 401
    assert _error(res) == "MFA_TOKEN_INVALID"


def test_verify_challenge_is_rate_limited_per_ip(
    client: TestClient, h: Harness
) -> None:
    body = {"mfa_token": "not-a-jwt", "code": "123456"}
    headers = {"X-Real-IP": "203.0.113.9"}
    codes = [
        client.post(f"{AUTH}/mfa/verify", json=body, headers=headers).status_code
        for _ in range(11)
    ]
    assert codes[:10] == [401] * 10
    assert codes[10] == 429


def test_resend_sends_a_fresh_email_code(client: TestClient, h: Harness) -> None:
    h.user.mfa_method = MfaMethod.email
    res = client.post(f"{AUTH}/mfa/resend", json={"mfa_token": _challenge(h.user)})
    assert res.status_code == 200, res.text
    dispatch = res.json()["data"]
    assert dispatch["channel"] == "email"

    # The resent code completes the challenge.
    res = client.post(
        f"{AUTH}/mfa/verify",
        json={"mfa_token": _challenge(h.user), "code": dispatch["simulated_code"]},
    )
    assert res.status_code == 200, res.text
    assert h.db.rows(AuditLog)[-1].new_value["mfa"] == "email"


def test_resend_for_totp_has_nothing_to_send(client: TestClient, h: Harness) -> None:
    h.user.mfa_method = MfaMethod.totp
    res = client.post(f"{AUTH}/mfa/resend", json={"mfa_token": _challenge(h.user)})
    assert res.status_code == 400
    assert _error(res) == "NOTHING_TO_RESEND"


def test_resend_for_user_without_mfa_is_rejected(client: TestClient, h: Harness) -> None:
    token = create_mfa_token(str(h.user.id), {"method": "email"})
    res = client.post(f"{AUTH}/mfa/resend", json={"mfa_token": token})
    assert res.status_code == 401
    assert _error(res) == "MFA_TOKEN_INVALID"
