"""Shared password field types.

bcrypt only looks at the first 72 bytes of a password and bcrypt 5 raises on
anything longer, so every field whose value gets hashed is capped at 72 UTF-8
bytes (not characters) here. Fields that are only verified (login, "confirm
your password") are left alone: ``verify_password`` returns False for them.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator, Field

BCRYPT_MAX_BYTES = 72
PASSWORD_TOO_LONG_MESSAGE = (
    "Password must be at most 72 bytes; non-English characters count as more than one."
)


def _check_bcrypt_length(value: str) -> str:
    if len(value.encode("utf-8")) > BCRYPT_MAX_BYTES:
        raise ValueError(PASSWORD_TOO_LONG_MESSAGE)
    return value


# A password that will be hashed with bcrypt.
NewPassword = Annotated[
    str, Field(min_length=8, max_length=128), AfterValidator(_check_bcrypt_length)
]
