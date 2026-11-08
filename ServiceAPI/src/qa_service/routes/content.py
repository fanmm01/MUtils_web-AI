"""Document, QA-pair and revision routes (A1 owner)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from qa_contracts.base import Page
from qa_contracts.errors import ErrorDetail, ValidationFailed
from qa_contracts.knowledge import (
    ChangeReceipt,
    Document,
    DocumentDetail,
    PutDocument,
    PutQA,
    QAPair,
)

from ..deps import (
    ContainerDep,
    ScopeDep,
    ensure_kb,
    require_kb_access,
    services_for,
)

router = APIRouter(tags=["content"])


def _require_kb(kb_id: str, body_kb_id: str) -> None:
    if kb_id != body_kb_id:
        raise ValidationFailed([ErrorDetail(field="kb_id", reason="must match the URL")])


@router.post("/v1/kbs/{kb_id}/documents", response_model=ChangeReceipt, status_code=202)
async def create_document(
    kb_id: str, body: PutDocument, container: ContainerDep, scope: ScopeDep
) -> ChangeReceipt:
    _require_kb(kb_id, body.kb_id)
    await ensure_kb(container, kb_id)
    require_kb_access(scope, kb_id)
    services = await services_for(container)
    return await services.content.put(body)


@router.get("/v1/kbs/{kb_id}/documents", response_model=Page[Document])
async def list_documents(
    kb_id: str,
    container: ContainerDep,
    scope: ScopeDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> Page[Document]:
    await ensure_kb(container, kb_id)
    require_kb_access(scope, kb_id)
    services = await services_for(container)
    return await services.content.list(kb_id, limit, cursor)


@router.get("/v1/documents/{document_id}", response_model=DocumentDetail)
async def get_document(
    document_id: str,
    container: ContainerDep,
    scope: ScopeDep,
    revision_id: str | None = None,
) -> DocumentDetail:
    services = await services_for(container)
    detail = await services.content.get(document_id, revision_id)
    require_kb_access(scope, detail.document.kb_id)
    return detail


@router.patch("/v1/documents/{document_id}", response_model=ChangeReceipt)
async def update_document(
    document_id: str, body: PutDocument, container: ContainerDep, scope: ScopeDep
) -> ChangeReceipt:
    await ensure_kb(container, body.kb_id)
    require_kb_access(scope, body.kb_id)
    services = await services_for(container)
    return await services.content.put(body, document_id=document_id)


@router.delete("/v1/documents/{document_id}", response_model=ChangeReceipt)
async def delete_document(
    document_id: str,
    container: ContainerDep,
    scope: ScopeDep,
    expected_revision_id: str | None = None,
) -> ChangeReceipt:
    # services_for first: scaffold must answer 501 before an access decision.
    services = await services_for(container)
    detail = await services.content.get(document_id)
    require_kb_access(scope, detail.document.kb_id)
    return await services.content.delete(document_id, expected_revision_id)


@router.post("/v1/kbs/{kb_id}/qa-pairs", response_model=ChangeReceipt, status_code=202)
async def create_qa(
    kb_id: str, body: PutQA, container: ContainerDep, scope: ScopeDep
) -> ChangeReceipt:
    _require_kb(kb_id, body.kb_id)
    await ensure_kb(container, kb_id)
    require_kb_access(scope, kb_id)
    services = await services_for(container)
    return await services.content.put_qa(body)


@router.get("/v1/kbs/{kb_id}/qa-pairs", response_model=Page[QAPair])
async def list_qa(
    kb_id: str,
    container: ContainerDep,
    scope: ScopeDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> Page[QAPair]:
    await ensure_kb(container, kb_id)
    require_kb_access(scope, kb_id)
    services = await services_for(container)
    return await services.content.list_qa(kb_id, limit, cursor)


@router.get("/v1/qa-pairs/{qa_id}", response_model=QAPair)
async def get_qa(qa_id: str, container: ContainerDep, scope: ScopeDep) -> QAPair:
    services = await services_for(container)
    pair = await services.content.get_qa(qa_id)
    require_kb_access(scope, pair.kb_id)
    return pair


@router.patch("/v1/qa-pairs/{qa_id}", response_model=ChangeReceipt)
async def update_qa(
    qa_id: str, body: PutQA, container: ContainerDep, scope: ScopeDep
) -> ChangeReceipt:
    await ensure_kb(container, body.kb_id)
    require_kb_access(scope, body.kb_id)
    services = await services_for(container)
    return await services.content.put_qa(body, qa_id=qa_id)


@router.delete("/v1/qa-pairs/{qa_id}", response_model=ChangeReceipt)
async def delete_qa(
    qa_id: str,
    container: ContainerDep,
    scope: ScopeDep,
    expected_revision_id: str | None = None,
) -> ChangeReceipt:
    services = await services_for(container)
    pair = await services.content.get_qa(qa_id)
    require_kb_access(scope, pair.kb_id)
    return await services.content.delete_qa(qa_id, expected_revision_id)


__all__ = ["router"]
