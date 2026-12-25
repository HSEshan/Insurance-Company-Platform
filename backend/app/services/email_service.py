"""Outbound email via SMTP (MailHog locally, real SMTP in production).

Kept separate from notification persistence so a mail outage never rolls back
an in-app notification the user already needs to see.
"""

from __future__ import annotations

import logging
from email.message import EmailMessage

import aiosmtplib

from app.core.config import settings

logger = logging.getLogger(__name__)


async def send_email(
    *, to: str, subject: str, body: str, message_id: str | None = None
) -> bool:
    """Send a plain-text email. Returns False (and logs) on failure."""
    if not settings.EMAIL_NOTIFICATIONS_ENABLED:
        logger.info("Email notifications disabled; skipping send to %s", to)
        return False

    try:
        sender = f"{settings.MAIL_FROM_NAME} <{settings.MAIL_FROM}>"
        # EmailMessage can accept a trailing newline in a single-line value.
        if any("\r" in value or "\n" in value for value in (sender, to, subject)):
            logger.error("Failed to send email: invalid header")
            return False
        message = EmailMessage()
        message["From"] = sender
        message["To"] = to
        if len(message["To"].addresses) != 1:
            logger.error("Failed to send email: expected one recipient")
            return False
        message["Subject"] = subject
        if message_id:
            message["Message-ID"] = message_id
        message.set_content(body)
        await aiosmtplib.send(
            message,
            hostname=settings.MAIL_SERVER,
            port=settings.MAIL_PORT,
            # MailHog accepts unauthenticated plaintext SMTP.
            start_tls=False,
            use_tls=False,
        )
    except Exception:
        logger.exception("Failed to send email to %s (%s)", to, subject)
        return False
    return True
