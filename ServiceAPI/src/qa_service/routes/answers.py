"""Search, ask, session and answer routes (A2 semantics, A1 route wiring)."""

from __future__ import annotations

import asyncio
import json
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse

from qa_contracts.answers import (
    Answer,
    AnswerHandle,
    AnswerTerminal,
    AskRequest,
    AskResponse,
    CitationDetail,
    CreateSession,
    SearchRequest,
    SearchResult,
    Session,
    SubmitAnswer,
    Turn,
)
from qa_contracts.errors import ErrorDetail, ValidationFailed
from qa_contracts.selection import SessionSelection, UpdateSessionSelection

from ..deps import (
    ContainerDep,
    PrincipalDep,
    ScopeDep,
    read_idempotency_key,
    services_for,
)

router = APIRouter(tags=["answers"])

#: Live SSE polls persisted events; kept short so a delta reaches the client
#: promptly without busy-waiting on SQLite.
SSE_POLL_SECONDS = 0.1
#: An idle stream emits a comment rather than inventing a terminal event.
SSE_IDLE_SECONDS = 15.0
#: SQLite signed 64-bit integer upper bound for event sequence cursors.
_MAX_EVENT_SEQ = (1 << 63) - 1


@router.post("/v1/search", response_model=SearchResult)
async def search(
    body: SearchRequest,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> SearchResult:
    services = await services_for(container)
    assert services.conversations is not None
    return await services.conversations.search(body, principal, scope)


@router.post("/v1/ask", response_model=AskResponse)
async def ask(
    body: AskRequest,
    request: Request,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> AskResponse:
    services = await services_for(container)
    assert services.conversations is not None
    key = read_idempotency_key(request)
    session_id = body.session_id
    submitted = SubmitAnswer(
        question=body.question,
        selection=body.selection,
        inference=body.inference,
    )
    # Plan §5.2: the idempotency lookup, optional auto-session creation, and
    # answer acceptance execute inside a single BEGIN IMMEDIATE transaction so
    # concurrent ``/v1/ask`` calls with ``session_id=None`` and the same key
    # share one session, one answer, and one execution.
    accepted = await services.conversations.accept_ask(
        submitted,
        principal,
        scope,
        session_id=session_id,
        key=key,
    )
    if accepted.status != AnswerTerminal.PENDING:
        return AskResponse(answer=accepted)
    # ``wait_seconds`` is a bound, not a promise: run in the background and give
    # the caller either the finished answer or a durable handle to poll/stream.
    services.conversations.start(accepted.answer_id, scope)
    deadline = asyncio.get_running_loop().time() + body.wait_seconds
    while asyncio.get_running_loop().time() < deadline:
        current = await services.conversations.get_answer(
            accepted.answer_id, principal, scope
        )
        if current.status != AnswerTerminal.PENDING:
            return AskResponse(answer=current)
        await asyncio.sleep(0.05)
    current = await services.conversations.get_answer(
        accepted.answer_id, principal, scope
    )
    if current.status != AnswerTerminal.PENDING:
        return AskResponse(answer=current)
    return AskResponse(
        handle=AnswerHandle(
            answer_id=accepted.answer_id,
            session_id=accepted.session_id,
            status=current.status,
            poll_url=f"/v1/answers/{accepted.answer_id}",
            events_url=f"/v1/answers/{accepted.answer_id}/events",
        )
    )


@router.post("/v1/sessions", response_model=Session, status_code=201)
async def create_session(
    body: CreateSession, container: ContainerDep, principal: PrincipalDep
) -> Session:
    services = await services_for(container)
    assert services.conversations is not None
    return await services.conversations.create(body, principal)


@router.get("/v1/sessions/{session_id}/history", response_model=list[Turn])
async def history(
    session_id: str, container: ContainerDep, principal: PrincipalDep, scope: ScopeDep
) -> list[Turn]:
    services = await services_for(container)
    assert services.conversations is not None
    # The current server grant travels with every history read: revoking a KB
    # must also close its old answers (§3.2.6), not just new lookups.
    return await services.conversations.history(session_id, principal, scope)


@router.get("/v1/sessions/{session_id}/selection", response_model=SessionSelection)
async def get_session_selection(
    session_id: str, container: ContainerDep, principal: PrincipalDep
) -> SessionSelection:
    services = await services_for(container)
    assert services.conversations is not None
    return await services.conversations.get_selection(session_id, principal)


@router.patch("/v1/sessions/{session_id}/selection", response_model=SessionSelection)
async def update_session_selection(
    session_id: str,
    body: UpdateSessionSelection,
    container: ContainerDep,
    principal: PrincipalDep,
) -> SessionSelection:
    services = await services_for(container)
    assert services.conversations is not None
    return await services.conversations.update_selection(session_id, body, principal)


@router.post("/v1/sessions/{session_id}/answers", response_model=AskResponse, status_code=202)
async def submit_answer(
    session_id: str,
    body: SubmitAnswer,
    request: Request,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> AskResponse:
    """Accept an answer and generate it in the background.

    The 202 response is a durable ``pending`` answer. ``GET /v1/answers/{id}/events``
    streams persisted events live until one terminal event arrives, and a
    reconnect with ``Last-Event-ID`` resumes without re-running generation.
    """
    services = await services_for(container)
    assert services.conversations is not None
    answer = await services.conversations.accept(
        session_id,
        body,
        principal,
        scope,
        key=read_idempotency_key(request),
    )
    if answer.status == AnswerTerminal.PENDING:
        services.conversations.start(answer.answer_id, scope)
    return AskResponse(answer=answer)


@router.get("/v1/answers/{answer_id}", response_model=Answer)
async def get_answer(
    answer_id: str, container: ContainerDep, principal: PrincipalDep, scope: ScopeDep
) -> Answer:
    services = await services_for(container)
    assert services.conversations is not None
    return await services.conversations.get_answer(answer_id, principal, scope)


@router.post("/v1/answers/{answer_id}/cancel", response_model=Answer)
async def cancel_answer(
    answer_id: str, container: ContainerDep, principal: PrincipalDep, scope: ScopeDep
) -> Answer:
    services = await services_for(container)
    assert services.conversations is not None
    # Cancelling must not disclose a revoked answer either: the read inside
    # checks the caller's current grant before returning any body (§3.2.6).
    return await services.conversations.cancel(answer_id, principal, scope)


@router.get(
    "/v1/answers/{answer_id}/citations/{citation_id}", response_model=CitationDetail
)
async def get_citation(
    answer_id: str,
    citation_id: str,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> CitationDetail:
    services = await services_for(container)
    assert services.conversations is not None
    return await services.conversations.get_citation(
        answer_id, citation_id, principal, scope
    )


def _reader_headers() -> dict[str, str]:
    return {
        "Cache-Control": "private, no-store",
        "Content-Security-Policy": (
            "default-src 'none'; style-src 'unsafe-inline'; img-src 'none';"
            " base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }


@router.get(
    "/v1/answers/{answer_id}/citations/{citation_id}/document",
    response_class=HTMLResponse,
    responses={200: {"content": {"text/markdown": {"schema": {"type": "string"}}}}},
)
async def citation_document(
    answer_id: str,
    citation_id: str,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
    format: Literal["html", "markdown"] = "html",
):
    """Read-only full document for one authorized citation.

    ``format=html`` is the human reader page; ``format=markdown`` is the exact
    same projection as ``text/markdown`` for agents and the CLI. Authorization
    and the pinned revision come from the same path as the citation detail.
    """
    services = await services_for(container)
    assert services.conversations is not None
    reading, detail = await services.conversations.citation_reading(
        answer_id, citation_id, principal, scope
    )
    if format not in {"html", "markdown"}:
        raise ValidationFailed(
            [ErrorDetail(field="format", reason="must be html or markdown")]
        )
    if format == "markdown":
        from ..citation_reading import CitationReadingService

        markdown = CitationReadingService.full_markdown(reading)
        return Response(
            content=markdown,
            media_type="text/markdown; charset=utf-8",
            headers=_reader_headers(),
        )
    from ..document_view import render_reader_page

    title = detail.document_title or detail.citation.revision_id
    meta = (
        f"{detail.kb_name} · 修订 {detail.citation.revision_id}"
        f" · 版本 {detail.citation.version_id}"
    )
    context = detail.context
    assert context is not None
    page = render_reader_page(
        title=title,
        meta=meta,
        projection_text=reading.projection.text,
        reading_format=reading.projection.reading_format,
        context=context,
    )
    return HTMLResponse(content=page.html, headers=_reader_headers())


@router.get(
    "/v1/answers/{answer_id}/events",
    responses={
        200: {
            "description": "Persisted answer event replay (JSON) or SSE replay",
            "content": {
                "application/json": {"schema": {"type": "array"}},
                "text/event-stream": {"schema": {"type": "string"}},
            },
        }
    },
)
async def answer_events(
    answer_id: str,
    request: Request,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
):
    services = await services_for(container)
    assert services.conversations is not None
    after = 0
    header = request.headers.get("Last-Event-ID")
    if header is not None:
        try:
            after = int(header)
        except ValueError as exc:
            raise ValidationFailed(
                [ErrorDetail(field="Last-Event-ID", reason="must be an integer")]
            ) from exc
        if after < 0 or after > _MAX_EVENT_SEQ:
            raise ValidationFailed(
                [
                    ErrorDetail(
                        field="Last-Event-ID",
                        reason=(
                            "must not be negative"
                            if after < 0
                            else f"must not exceed {_MAX_EVENT_SEQ}"
                        ),
                    )
                ]
            )
    # Every replay and live poll below uses this scope: a revoked KB must not
    # keep streaming historical answer events.
    events = await services.conversations.answer_events(
        answer_id, principal, after, limit=200, access=scope
    )
    accept = request.headers.get("Accept", "")
    if "text/event-stream" in accept.lower():
        async def stream():
            seen = after
            pending = list(events)
            idle_since = asyncio.get_running_loop().time()
            terminal_seen = False
            while True:
                for event in pending:
                    seen = event.seq
                    payload = json.dumps(
                        event.model_dump(mode="json"),
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    yield (
                        f"id: {event.seq}\n"
                        f"event: {event.event}\n"
                        f"data: {payload}\n\n"
                    )
                    if event.event in {
                        "answer.completed",
                        "answer.refused",
                        "answer.failed",
                        "answer.cancelled",
                    }:
                        terminal_seen = True
                if terminal_seen:
                    return
                answer = await services.conversations.get_answer(
                    answer_id, principal, scope
                )
                if answer.status != AnswerTerminal.PENDING:
                    # The terminal state is durable but its event write may have
                    # raced; drain one final time and then stop.
                    pending = await services.conversations.answer_events(
                        answer_id, principal, seen, limit=200, access=scope
                    )
                    if pending:
                        continue
                    return
                if asyncio.get_running_loop().time() - idle_since > SSE_IDLE_SECONDS:
                    # An idle keep-alive comment keeps intermediaries open without
                    # inventing a terminal event the server has not observed.
                    idle_since = asyncio.get_running_loop().time()
                    yield ": keep-alive\n\n"
                await asyncio.sleep(SSE_POLL_SECONDS)
                pending = await services.conversations.answer_events(
                    answer_id, principal, seen, limit=200, access=scope
                )

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    all_events = list(events)
    batch = events
    while len(batch) == 200:
        batch = await services.conversations.answer_events(
            answer_id, principal, batch[-1].seq, limit=200, access=scope
        )
        if not batch:
            break
        all_events.extend(batch)
    return [
        {"id": event.seq, "event": event.event, "data": event.model_dump(mode="json")}
        for event in all_events
    ]
