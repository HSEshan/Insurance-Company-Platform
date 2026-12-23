"""FastAPI application factory and global wiring."""

from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.v1.router import api_router
from app.core import request_context, storage
from app.core.config import settings
from app.core.exceptions import AppError
from app.core.redis_client import redis_client
from app.workers import tasks as worker_tasks

logging.basicConfig(level=settings.LOG_LEVEL)
logger = logging.getLogger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting %s (%s)", settings.APP_NAME, settings.APP_ENV)
    try:
        await storage.ensure_buckets()
    except Exception:
        # Object storage is only needed for document endpoints, so a MinIO
        # outage should degrade uploads rather than block the whole API.
        logger.warning("Could not reach MinIO; document uploads unavailable.")
    yield
    # Let PDFs/emails that fell back to running inline (broker down) finish.
    await worker_tasks.drain_inline_tasks(timeout=10)
    # A publish hung on a dead Redis must not hold container stop for minutes.
    worker_tasks.shutdown_publish_executor()
    await redis_client.aclose()


# Tag order and descriptions for the Swagger UI at /api/docs.
OPENAPI_TAGS: list[dict[str, str]] = [
    {"name": "health", "description": "Liveness and readiness probes."},
    {"name": "public", "description": "Unauthenticated landing-page config."},
    {"name": "auth", "description": "Registration, login, tokens and passwords."},
    {"name": "mfa", "description": "Email/phone verification and two-factor auth."},
    {"name": "admin", "description": "Staff user management (Super Admin only)."},
    {"name": "customers", "description": "Customer profiles and their related records."},
    {"name": "quotes", "description": "Rating, quotes and underwriting decisions."},
    {"name": "policies", "description": "Policy lifecycle and endorsements."},
    {"name": "claims", "description": "Claims lifecycle, notes and disputes."},
    {"name": "documents", "description": "Document uploads and downloads (object storage)."},
    {"name": "payments", "description": "Premium payments, receipts and voids."},
    {"name": "notifications", "description": "In-app notifications for the current user."},
    {"name": "audit", "description": "Append-only audit trail (Manager and up)."},
    {"name": "reports", "description": "Role dashboards and management reports."},
    {"name": "chat", "description": "Live chat for visitors and customers."},
]

app = FastAPI(
    title=settings.APP_NAME,
    version="0.1.0",
    description=(
        "Insurance back-office API. Every response uses the envelope "
        "`{success, data, meta, error}`; errors carry `error.code` and `error.message`. "
        "Authenticate with `Authorization: Bearer <access token>`."
    ),
    openapi_tags=OPENAPI_TAGS,
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _parse_request_id(raw: str | None) -> uuid.UUID:
    if raw:
        try:
            return uuid.UUID(raw)
        except (ValueError, AttributeError, TypeError):
            pass
    return uuid.uuid4()


def _client_ip(request: Request) -> str | None:
    """Best-effort client address for the audit trail; never raises.

    In production the API port is bound to 127.0.0.1 behind host Nginx
    (deploy/nginx/), which overwrites ``X-Real-IP`` with ``$remote_addr``, so
    that header is the trustworthy one. ``X-Forwarded-For`` is *appended* to
    (``$proxy_add_x_forwarded_for``): its left-most hops are whatever the client
    sent, and only the right-most hop was written by our proxy. Every candidate
    is validated; an unusable value falls through to the next source and
    finally to ``None`` rather than failing the audited write.
    """
    real_ip = request_context.normalize_ip(request.headers.get("X-Real-IP"))
    if real_ip:
        return real_ip
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        nearest_hop = request_context.normalize_ip(forwarded.rsplit(",", 1)[-1])
        if nearest_hop:
            return nearest_hop
    if request.client:
        return request_context.normalize_ip(request.client.host)
    return None


@app.middleware("http")
async def add_request_context(request: Request, call_next):
    """Stamp every request with a correlating id + forensic metadata for audit."""
    request_id = _parse_request_id(request.headers.get("X-Request-ID"))
    request.state.request_id = str(request_id)
    request_context.set_request_context(
        request_id=request_id,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("User-Agent"),
    )
    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = str(request_id)
        return response
    finally:
        request_context.clear_request_context()


def _error_response(
    status_code: int,
    code: str,
    message: str,
    details: dict | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        headers=headers,
        content={
            "success": False,
            "data": None,
            "meta": None,
            "error": {"code": code, "message": message, "details": details or {}},
        },
    )


@app.exception_handler(AppError)
async def app_error_handler(_: Request, exc: AppError) -> JSONResponse:
    return _error_response(
        exc.status_code,
        exc.code,
        exc.message,
        exc.details,
        getattr(exc, "headers", None),
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(_: Request, exc: StarletteHTTPException) -> JSONResponse:
    return _error_response(exc.status_code, "HTTP_ERROR", str(exc.detail))


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _: Request, exc: RequestValidationError
) -> JSONResponse:
    # ``input`` is what the client sent: a missing field makes it the whole body,
    # passwords and SSN included, and a NaN in it can't be written as JSON.
    errors = [{k: v for k, v in e.items() if k != "input"} for e in exc.errors()]
    return _error_response(
        422,
        "VALIDATION_ERROR",
        "Request validation failed.",
        {"errors": jsonable_encoder(errors)},
    )


def _contains_nul(value: object) -> bool:
    if isinstance(value, dict):
        return any(_contains_nul(k) or _contains_nul(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_contains_nul(item) for item in value)
    return isinstance(value, str) and "\x00" in value


async def reject_nul(request: Request) -> None:
    location = "query"
    if not any("\x00" in k or "\x00" in v for k, v in request.query_params.multi_items()):
        # FastAPI has already parsed and cached JSON for body routes. Skip file streams.
        media = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        is_json = not media or media == "application/json" or (
            media.startswith("application/") and media.endswith("+json")
        )
        if not is_json or not request.scope["route"].body_field:
            return
        if not await request.body() or not _contains_nul(await request.json()):
            return
        location = "body"
    raise RequestValidationError(
        [{"loc": [location], "msg": "NUL characters are not allowed.", "type": "value_error"}]
    )


app.include_router(
    api_router, prefix=settings.API_V1_PREFIX, dependencies=[Depends(reject_nul)]
)


@app.get("/", tags=["health"], summary="API index", description="Name and docs link.")
async def root() -> dict:
    return {"name": settings.APP_NAME, "docs": "/api/docs"}
