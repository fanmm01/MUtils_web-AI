"""Import, upload, source-sync, source-root and version routes (A1 owner)."""

from __future__ import annotations

import asyncio
import tempfile
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Request

from qa_contracts.errors import (
    ErrorDetail,
    PermissionDenied,
    ProviderUnavailable,
    ValidationFailed,
)
from qa_contracts.knowledge import (
    ChangeReceipt,
    ImportPreview,
    ImportPreviewRequest,
    ImportRequest,
    ImportResolution,
    ImportURLRequest,
    ResolveImportConflicts,
    Selection,
    SourceManifest,
    UploadBatch,
    UploadManifest,
)

from ..deps import (
    ContainerDep,
    PrincipalDep,
    ScopeDep,
    ensure_kb,
    require_kb_manage,
    services_for,
)

router = APIRouter(tags=["imports"])


def _require_kb(kb_id: str, body_kb_id: str) -> None:
    if kb_id != body_kb_id:
        raise ValidationFailed([ErrorDetail(field="kb_id", reason="must match the URL")])


async def _require_upload_source(
    container: ContainerDep, scope, source_id: str
) -> None:
    """A batch may only be touched by a caller granted its knowledge base.

    Knowing a ``source_id``/``batch_id`` is not authorization: without this a
    caller could push bytes into a restricted base's upload root.
    """
    services = await services_for(container)
    source = await services.sources.get(source_id)
    require_kb_manage(scope, source.kb_id)


@router.post("/v1/uploads", response_model=UploadBatch, status_code=202)
async def begin_upload(
    manifest: UploadManifest, container: ContainerDep, scope: ScopeDep
) -> UploadBatch:
    await _require_upload_source(container, scope, manifest.source_id)
    services = await services_for(container)
    return await services.uploads.begin(manifest)


@router.put(
    "/v1/uploads/{batch_id}/files",
    status_code=202,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/octet-stream": {
                    "schema": {"type": "string", "format": "binary"}
                }
            },
        }
    },
)
async def upload_file(
    batch_id: str,
    relative_path: str,
    request: Request,
    container: ContainerDep,
    scope: ScopeDep,
) -> None:
    services = await services_for(container)
    await _require_upload_source(
        container, scope, await services.uploads.batch_source(batch_id)
    )
    max_bytes = services.uploads.max_bytes
    with tempfile.SpooledTemporaryFile(max_size=min(max_bytes, 1024 * 1024), mode="w+b") as payload:
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > max_bytes:
                raise ValidationFailed(
                    [ErrorDetail(field="file", reason="exceeds the size limit")]
                )
            payload.write(chunk)
        payload.seek(0)
        await services.uploads.write(batch_id, relative_path, payload)


@router.post("/v1/uploads/{batch_id}/complete", response_model=SourceManifest, status_code=202)
async def complete_upload(
    batch_id: str, container: ContainerDep, scope: ScopeDep
) -> SourceManifest:
    services = await services_for(container)
    await _require_upload_source(
        container, scope, await services.uploads.batch_source(batch_id)
    )
    return await services.uploads.finish(batch_id)


@router.post(
    "/v1/kbs/{kb_id}/imports/preview", response_model=ImportPreview, status_code=202
)
async def preview_import(
    kb_id: str, body: ImportPreviewRequest, container: ContainerDep, scope: ScopeDep
) -> ImportPreview:
    _require_kb(kb_id, body.kb_id)
    await ensure_kb(container, kb_id)
    require_kb_manage(scope, kb_id)
    services = await services_for(container)
    manifest = await _manifest_for(services, body, scope)
    return await services.imports.preview(body, manifest)


@router.post(
    "/v1/kbs/{kb_id}/imports/{preview_id}/resolve",
    response_model=ImportResolution,
    status_code=200,
)
async def resolve_import_conflicts(
    kb_id: str,
    preview_id: str,
    body: ResolveImportConflicts,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
) -> ImportResolution:
    """Freeze one explicit conflict decision set; it writes no documents."""
    _require_kb(kb_id, body.kb_id)
    if preview_id != body.preview_id:
        raise ValidationFailed([ErrorDetail(field="preview_id", reason="must match the URL")])
    if not idempotency_key.strip():
        raise ValidationFailed(
            [ErrorDetail(field="Idempotency-Key", reason="must not be empty")]
        )
    if not principal.is_admin:
        raise PermissionDenied("resolve import conflicts")
    await ensure_kb(container, kb_id)
    require_kb_manage(scope, kb_id)
    services = await services_for(container)
    return await services.imports.resolve(body, scope, idempotency_key)


def _extract_fallback_html(data: bytes) -> tuple[bytes, str] | None:
    from bs4 import BeautifulSoup

    import docloc
    from docloc.parsers.html import decode_html

    html_text, _encoding = decode_html(data, docloc.ParseOptions())
    soup = BeautifulSoup(html_text, "html.parser")
    head_title = soup.head.find("title") if soup.head is not None else None
    title_tag = head_title or soup.find("title")
    page_title = " ".join(title_tag.get_text(" ").split())[:400] if title_tag else ""
    base_strip_tags = (
        "nav",
        "footer",
        "aside",
        "form",
        "script",
        "style",
        "noscript",
        "svg",
    )
    body_candidate = soup.body if soup.body is not None else soup
    candidates = [
        (soup.find("article"), base_strip_tags),
        (soup.find("main"), base_strip_tags),
        (body_candidate, ("header", *base_strip_tags)),
    ]
    for container, strip_tags in candidates:
        if container is None:
            continue
        for tag in container.find_all(list(strip_tags)):
            tag.decompose()
        if container.get_text(" ", strip=True):
            wrapped = f'<html><head><meta charset="utf-8"></head><body>{container}</body></html>'
            return wrapped.encode("utf-8"), page_title
    return None


def _markdown_table(block) -> str:  # type: ignore[no-untyped-def]
    if not block.rows:
        return block.text
    width = max(len(row.cells) for row in block.rows)

    def _fmt(cells: tuple[str, ...]) -> str:
        padded = [*cells, *([""] * (width - len(cells)))]
        escaped = [cell.replace("|", "\\|") for cell in padded]
        return "| " + " | ".join(escaped) + " |"

    header = _fmt(block.rows[0].cells)
    separator = "| " + " | ".join(["---"] * width) + " |"
    body = [_fmt(row.cells) for row in block.rows[1:]]
    return "\n".join([header, separator, *body])


def _serialize_html_blocks(blocks) -> str:  # type: ignore[no-untyped-def]
    import docloc

    parts: list[str] = []
    prev_heading: str | None = None
    for block in blocks:
        if block.locator.kind == docloc.LocatorKind.HTML_TABLE or block.rows:
            parts.append(_markdown_table(block))
            continue
        text = block.text.strip()
        if not text:
            continue
        heading = block.heading.strip() if block.heading else None
        if heading and text == heading and heading != prev_heading:
            parts.append(f"# {text}")
            prev_heading = heading
        else:
            parts.append(block.text)
            if heading:
                prev_heading = heading
    return "\n\n".join(parts)


@router.post(
    "/v1/kbs/{kb_id}/imports/url", response_model=ChangeReceipt, status_code=202
)
async def import_url(
    kb_id: str, body: ImportURLRequest, container: ContainerDep, scope: ScopeDep
) -> ChangeReceipt:
    import docloc
    from kb_management.personal_formats import extract_article
    from qa_infrastructure.web_fetch import canonical_url, fetch_public_html

    await ensure_kb(container, kb_id)
    require_kb_manage(scope, kb_id)
    services = await services_for(container)
    source = canonical_url(body.url)
    final_url, data = await fetch_public_html(source)
    article = await asyncio.to_thread(extract_article, data, str(final_url))
    if article is not None:
        title = article.title or source.host
        markdown = article.markdown
    else:
        try:
            extracted = await asyncio.to_thread(_extract_fallback_html, data)
        except docloc.ParseError as exc:
            raise ProviderUnavailable("no article could be extracted from the page") from exc
        if extracted is None:
            raise ProviderUnavailable("no article could be extracted from the page")
        body_html, page_title = extracted
        try:
            parsed = await asyncio.to_thread(
                docloc.HtmlParser().parse,
                body_html,
                docloc.ParseOptions(),
                kind="html",
                source_name=source.host,
            )
        except docloc.ParseError:
            parsed = None
        if parsed is None or not any(block.text.strip() for block in parsed.blocks):
            raise ProviderUnavailable("no article could be extracted from the page")
        raw_title = page_title or next(
            (block.heading for block in parsed.blocks if block.heading), None
        )
        title = (" ".join(raw_title.split())[:400] if raw_title else "") or source.host
        markdown = _serialize_html_blocks(parsed.blocks)
    return await services.content.put_web_article(kb_id, str(source), title, markdown)


@router.post("/v1/kbs/{kb_id}/imports", response_model=ChangeReceipt, status_code=202)
async def import_documents(
    kb_id: str, body: ImportRequest, container: ContainerDep, scope: ScopeDep
) -> ChangeReceipt:
    _require_kb(kb_id, body.kb_id)
    await ensure_kb(container, kb_id)
    require_kb_manage(scope, kb_id)
    services = await services_for(container)
    manifest = await _manifest_for(services, body, scope)
    job = await services.imports.apply(body, manifest, scope)
    # The confirmed import publishes its built snapshot on completion unless
    # the caller staged it, so ``requires_publish`` only mirrors that choice.
    return ChangeReceipt(
        kb_id=kb_id, job_id=job.job_id, requires_publish=body.stage
    )


@router.post("/v1/sources/{source_id}/sync", response_model=ChangeReceipt, status_code=202)
async def sync_source(
    source_id: str,
    body: Selection,
    container: ContainerDep,
    scope: ScopeDep,
    mode: Literal["merge", "mirror"] = "merge",
    stage: bool = False,
) -> ChangeReceipt:
    services = await services_for(container)
    source = await services.sources.get(source_id)
    require_kb_manage(scope, source.kb_id)
    job = await services.imports.sync(source, body, scope, mode=mode, stage=stage)
    return ChangeReceipt(
        kb_id=source.kb_id, job_id=job.job_id, requires_publish=stage
    )


async def _manifest_for(services, request, scope) -> SourceManifest:  # type: ignore[no-untyped-def]
    """Server-side scan of the authorized source; clients never send a path."""
    source = await services.sources.get(request.source_id)
    require_kb_manage(scope, source.kb_id)
    if source.kb_id != request.kb_id:
        raise ValidationFailed(
            [
                ErrorDetail(
                    field="source_id",
                    reason="does not belong to the requested knowledge base",
                )
            ]
        )
    return await services.imports.scan(source, request.selection)


__all__ = ["router"]
