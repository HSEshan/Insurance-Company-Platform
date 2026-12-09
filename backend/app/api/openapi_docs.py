"""OpenAPI helpers: document the standard error envelope on each operation.

These only affect the generated schema; the runtime error bodies come from the
exception handlers in ``app.main``.
"""

from __future__ import annotations

from typing import Any

from app.schemas.common import ErrorEnvelope

_ERROR_DESCRIPTIONS: dict[int, str] = {
    400: "Bad request (`BAD_REQUEST`).",
    401: "Missing, invalid or expired credentials (`UNAUTHORIZED` / `HTTP_ERROR`).",
    403: "Authenticated but not allowed: role, ownership or deactivated account "
    "(`FORBIDDEN` / `HTTP_ERROR`).",
    404: "The resource does not exist or is not visible to the caller (`NOT_FOUND`).",
    409: "The request conflicts with the resource's current state (`CONFLICT` or a "
    "more specific code).",
    413: "The file exceeds the upload size limit (`FILE_TOO_LARGE`).",
    415: "The file type is not on the upload allowlist (`UNSUPPORTED_MEDIA_TYPE`).",
    422: "Request validation failed (`VALIDATION_ERROR`); `error.details.errors` lists "
    "the failing fields.",
    429: "Too many requests from this client or account (`RATE_LIMITED`); retry after "
    "the `Retry-After` header's seconds.",
    503: "A backing service is temporarily unavailable; retry shortly.",
}


def error_responses(*status_codes: int) -> dict[int | str, dict[str, Any]]:
    """Build a FastAPI ``responses=`` mapping for the given error status codes."""
    return {
        code: {"model": ErrorEnvelope, "description": _ERROR_DESCRIPTIONS[code]}
        for code in status_codes
    }
