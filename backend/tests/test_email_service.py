"""Unit tests for email dispatch: feature flag, message assembly and failures."""

from __future__ import annotations

import logging
from email.message import EmailMessage
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.services import email_service


@pytest.mark.asyncio
async def test_send_email_respects_feature_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "EMAIL_NOTIFICATIONS_ENABLED", False)
    called = {"n": 0}

    async def _boom(*_args, **_kwargs):
        called["n"] += 1
        raise AssertionError("SMTP should not be contacted when disabled")

    monkeypatch.setattr(email_service.aiosmtplib, "send", _boom)
    assert await email_service.send_email(to="a@b.com", subject="x", body="y") is False
    assert called["n"] == 0


@pytest.mark.asyncio
async def test_send_email_builds_the_message_and_sends_plaintext_smtp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "EMAIL_NOTIFICATIONS_ENABLED", True)
    monkeypatch.setattr(settings, "MAIL_SERVER", "mailhog")
    monkeypatch.setattr(settings, "MAIL_PORT", 2525)
    monkeypatch.setattr(settings, "MAIL_FROM", "noreply@insureco.com")
    monkeypatch.setattr(settings, "MAIL_FROM_NAME", "InsureCo")
    sent: list[tuple[EmailMessage, dict]] = []

    async def _send(message, **kwargs):
        sent.append((message, kwargs))

    monkeypatch.setattr(email_service.aiosmtplib, "send", _send)

    ok = await email_service.send_email(
        to="dana@example.com",
        subject="Policy bound",
        message_id="<notice@example.com>",
        body="Your policy is active — café."
    )

    assert ok is True
    [(message, kwargs)] = sent
    assert message["Message-ID"] == "<notice@example.com>"
    assert message["From"] == "InsureCo <noreply@insureco.com>"
    assert message["To"] == "dana@example.com"
    assert message["Subject"] == "Policy bound"
    assert message.get_content_type() == "text/plain"
    assert message.get_content().strip() == "Your policy is active — café."
    assert kwargs == {
        "hostname": "mailhog",
        "port": 2525,
        "start_tls": False,
        "use_tls": False,
    }


@pytest.mark.asyncio
async def test_send_email_failure_returns_false_and_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "EMAIL_NOTIFICATIONS_ENABLED", True)

    async def _refused(*_args, **_kwargs):
        raise ConnectionRefusedError("SMTP down")

    monkeypatch.setattr(email_service.aiosmtplib, "send", _refused)

    with caplog.at_level(logging.ERROR, logger=email_service.logger.name):
        ok = await email_service.send_email(to="a@b.com", subject="Hello", body="x")

    assert ok is False
    [record] = caplog.records
    assert record.getMessage() == "Failed to send email to a@b.com (Hello)"
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], ConnectionRefusedError)


@pytest.mark.asyncio
async def test_send_email_disabled_logs_the_skip(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "EMAIL_NOTIFICATIONS_ENABLED", False)

    with caplog.at_level(logging.INFO, logger=email_service.logger.name):
        assert await email_service.send_email(to="a@b.com", subject="x", body="y") is False

    assert [r.getMessage() for r in caplog.records] == [
        "Email notifications disabled; skipping send to a@b.com"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["subject", "to"])
@pytest.mark.parametrize("suffix", ["\r\nBcc: extra@example.com", "\n"])
async def test_invalid_header_fails_before_smtp(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    field: str,
    suffix: str,
) -> None:
    monkeypatch.setattr(settings, "EMAIL_NOTIFICATIONS_ENABLED", True)
    send = AsyncMock()
    monkeypatch.setattr(email_service.aiosmtplib, "send", send)
    headers = {"to": "a@example.com", "subject": "Hello"}
    headers[field] += suffix
    assert await email_service.send_email(**headers, body="text") is False
    send.assert_not_awaited()
    assert "Failed to send email" in caplog.text


async def test_reject_extra_recipient(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(settings, "EMAIL_NOTIFICATIONS_ENABLED", True)
    send = AsyncMock()
    monkeypatch.setattr(email_service.aiosmtplib, "send", send)
    assert not await email_service.send_email(
        to="a@example.com, b@example.com", subject="Private", body="text"
    )
    send.assert_not_awaited()
