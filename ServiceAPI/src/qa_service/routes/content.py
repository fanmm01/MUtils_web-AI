"""Document, QA-pair and revision routes (A1 owner)."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse, PlainTextResponse

from qa_contracts.answers import DocumentReadingPreview
from qa_contracts.base import Page
from qa_contracts.errors import ErrorDetail, ValidationFailed
from qa_contracts.knowledge import (
    ChangeReceipt,
    Chunk,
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
    require_kb_manage,
    require_kb_read,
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
    require_kb_manage(scope, kb_id)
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
    require_kb_read(scope, kb_id)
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
    require_kb_read(scope, detail.document.kb_id)
    return detail


@router.get("/v1/documents/{document_id}/chunks", response_model=Page[Chunk])
async def list_document_chunks(
    document_id: str, container: ContainerDep, scope: ScopeDep,
    revision_id: Annotated[str, Query(min_length=1)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[int, Query(ge=0)] = 0,
) -> Page[Chunk]:
    services = await services_for(container)
    detail = await services.content.get(document_id, revision_id)
    require_kb_read(scope, detail.document.kb_id)
    assert container.revision_evidence_reader is not None
    chunks, _ = await container.revision_evidence_reader.load_document_chunks(
        detail.revision, detail.document.kb_id, scope,
    )
    chunks.sort(key=lambda chunk: chunk.ordinal)
    end = cursor + limit
    return Page(items=chunks[cursor:end], next_cursor=str(end) if end < len(chunks) else None)


@router.get("/v1/documents/{document_id}/preview", response_model=DocumentReadingPreview)
async def preview_document(
    document_id: str,
    container: ContainerDep,
    scope: ScopeDep,
    revision_id: Annotated[str, Query(min_length=1)],
) -> DocumentReadingPreview:
    """Bounded reading preview for the revision the document list showed."""
    services = await services_for(container)
    detail = await services.content.get(document_id, revision_id)
    require_kb_read(scope, detail.document.kb_id)
    from ..citation_reading import DocumentReadingService

    reader = DocumentReadingService(services.content, container.revision_evidence_reader)
    detail, revision, projection, context = await reader.preview(
        document_id,
        revision_id,
        title=detail.document.title,
        kb_name="",
        kb_id=detail.document.kb_id,
        access=scope,
    )
    return DocumentReadingPreview(
        document_id=detail.document.document_id,
        revision_id=revision.revision_id,
        revision_digest=revision.digest(),
        kb_id=detail.document.kb_id,
        document_title=detail.document.title,
        kb_name="",
        context=context,
        document_path=DocumentReadingService.reading_path(document_id, revision_id),
    )


@router.get(
    "/v1/documents/{document_id}/read",
    response_class=HTMLResponse,
    responses={200: {"content": {"text/markdown": {"schema": {"type": "string"}}}}},
)
async def read_document(
    document_id: str,
    container: ContainerDep,
    scope: ScopeDep,
    revision_id: Annotated[str, Query(min_length=1)],
    format: Literal["html", "markdown"] = "html",
):
    """Read HTML or Markdown for a fixed revision."""
    services = await services_for(container)
    detail = await services.content.get(document_id, revision_id)
    require_kb_read(scope, detail.document.kb_id)
    from kb_management.reading import preview_context

    from ..citation_reading import DocumentReadingService
    from ..document_view import render_reader_page

    reader = DocumentReadingService(services.content, container.revision_evidence_reader)
    detail, revision, projection = await reader.full(document_id, revision_id, access=scope)
    reader_headers = {
        "Cache-Control": "private, no-store",
        "Content-Security-Policy": (
            "default-src 'none'; style-src 'unsafe-inline'; img-src 'none';"
            " base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }
    if format == "markdown":
        from ..citation_reading import projection_markdown

        return PlainTextResponse(
            projection_markdown(projection), media_type="text/markdown", headers=reader_headers,
        )
    page = render_reader_page(
        title=detail.document.title,
        meta=f"指定修订 {revision.revision_id} · 知识库 {detail.document.kb_id}",
        projection_text=projection.text,
        reading_format=projection.reading_format,
        context=preview_context(projection, lines=0),
    )
    return HTMLResponse(content=page.html, headers=reader_headers)


@router.patch("/v1/documents/{document_id}", response_model=ChangeReceipt)
async def update_document(
    document_id: str, body: PutDocument, container: ContainerDep, scope: ScopeDep
) -> ChangeReceipt:
    await ensure_kb(container, body.kb_id)
    require_kb_manage(scope, body.kb_id)
    services = await services_for(container)
    detail = await services.content.get(document_id)
    require_kb_manage(scope, detail.document.kb_id)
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
    require_kb_manage(scope, detail.document.kb_id)
    return await services.content.delete(document_id, expected_revision_id)


@router.post("/v1/kbs/{kb_id}/qa-pairs", response_model=ChangeReceipt, status_code=202)
async def create_qa(
    kb_id: str, body: PutQA, container: ContainerDep, scope: ScopeDep
) -> ChangeReceipt:
    _require_kb(kb_id, body.kb_id)
    await ensure_kb(container, kb_id)
    require_kb_manage(scope, kb_id)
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
    require_kb_read(scope, kb_id)
    services = await services_for(container)
    return await services.content.list_qa(kb_id, limit, cursor)


@router.get("/v1/qa-pairs/{qa_id}", response_model=QAPair)
async def get_qa(qa_id: str, container: ContainerDep, scope: ScopeDep) -> QAPair:
    services = await services_for(container)
    pair = await services.content.get_qa(qa_id)
    require_kb_read(scope, pair.kb_id)
    return pair


@router.patch("/v1/qa-pairs/{qa_id}", response_model=ChangeReceipt)
async def update_qa(
    qa_id: str, body: PutQA, container: ContainerDep, scope: ScopeDep
) -> ChangeReceipt:
    await ensure_kb(container, body.kb_id)
    require_kb_manage(scope, body.kb_id)
    services = await services_for(container)
    pair = await services.content.get_qa(qa_id)
    require_kb_manage(scope, pair.kb_id)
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
    require_kb_manage(scope, pair.kb_id)
    return await services.content.delete_qa(qa_id, expected_revision_id)


__all__ = ["router"]
