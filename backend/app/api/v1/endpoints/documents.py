"""Document upload, download, verification, and deletion endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import MAX_PAGE, get_current_user
from app.api.openapi_docs import error_responses
from app.core.database import get_db
from app.models.enums import DocumentOwnerType, DocumentType
from app.models.user import User
from app.schemas.common import Envelope, Meta, ok
from app.schemas.document import (
    DocumentCreate,
    DocumentDownload,
    DocumentPresignRequest,
    DocumentPresignResponse,
    DocumentRead,
)
from app.services import document_service

router = APIRouter(prefix="/documents", tags=["documents"])


@router.post(
    "/presign-upload",
    response_model=Envelope[DocumentPresignResponse],
    summary="Get a presigned upload URL",
    responses=error_responses(401, 403, 404, 413, 415, 422),
)
async def presign_upload(
    payload: DocumentPresignRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Issue a short-lived URL the browser uploads to directly."""
    result = await document_service.presign_upload(db, current_user, payload)
    return ok(result)


@router.post(
    "",
    response_model=Envelope[DocumentRead],
    status_code=status.HTTP_201_CREATED,
    summary="Record an uploaded document",
    responses=error_responses(401, 403, 404, 409, 413, 415, 422, 503),
)
async def create_document(
    payload: DocumentCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Record metadata for a file that has finished uploading."""
    document = await document_service.record_document(db, current_user, payload)
    return ok(DocumentRead.model_validate(document))


@router.get(
    "",
    response_model=Envelope[list[DocumentRead]],
    summary="List documents for an owner",
    description="Owner is a customer, policy or claim.",
    responses=error_responses(401, 403, 404, 422),
)
async def list_documents(
    owner_type: DocumentOwnerType = Query(...),
    owner_id: uuid.UUID = Query(...),
    document_type: DocumentType | None = Query(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    page: Annotated[
        int | None, Query(ge=1, le=MAX_PAGE, json_schema_extra={"maximum": MAX_PAGE})
    ] = None,
    per_page: Annotated[int | None, Query(ge=1, le=200)] = None,
) -> dict:
    # Existing owner views request the full list.
    limit = (per_page or 50) if page is not None or per_page is not None else None
    documents = await document_service.list_documents(
        db,
        current_user,
        owner_type=owner_type,
        owner_id=owner_id,
        document_type=document_type,
        offset=((page or 1) - 1) * (limit or 0),
        limit=limit,
    )
    meta = None
    if limit is not None:
        total = await document_service.count_documents(db, owner_type, owner_id, document_type)
        meta = Meta(page=page or 1, per_page=limit, total=total)
    return ok([DocumentRead.model_validate(d) for d in documents], meta)


@router.get(
    "/{document_id}/download",
    response_model=Envelope[DocumentDownload],
    summary="Get a document download URL",
    description="Returns a short-lived presigned URL.",
    responses=error_responses(401, 403, 404, 422),
)
async def download_document(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return ok(await document_service.build_download(db, document_id, current_user))


@router.post(
    "/{document_id}/verify",
    response_model=Envelope[DocumentRead],
    summary="Mark a document as verified",
    description="Staff only.",
    responses=error_responses(401, 403, 404, 422),
)
async def verify_document(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    document = await document_service.verify_document(db, document_id, current_user)
    return ok(DocumentRead.model_validate(document))


@router.delete(
    "/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a document",
    description="Soft delete; the object is removed by a cleanup job.",
    responses=error_responses(401, 403, 404, 422),
)
async def delete_document(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    await document_service.delete_document(db, document_id, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
