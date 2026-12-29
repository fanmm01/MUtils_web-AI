"""Job and widget-ticket routes (A1 owner).

Job state is durable (SQLite); events are persisted before they are streamed, so
a reconnect with ``Last-Event-ID`` replays without re-running the job.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta

from fastapi import APIRouter, Header
from fastapi.responses import StreamingResponse

from qa_contracts.base import ContractModel, utc_now
from qa_contracts.errors import Conflict, ErrorDetail, PermissionDenied, ValidationFailed
from qa_contracts.models import AccessScope, InstallPlan, TransferHandle
from qa_contracts.operations import (
    Job,
    JobCommand,
    JobEvent,
    JobEventV2,
    JobKind,
    JobState,
    WidgetTicket,
)

from ..deps import (
    ContainerDep,
    PrincipalDep,
    ScopeDep,
    require_kb_admin,
    require_kb_manage,
    require_kb_read,
    services_for,
)
from ..identity import install_identity_drift as _install_identity_drift

router = APIRouter(tags=["operations"])


class JobEventEnvelope(ContractModel):
    """P2 JSON replay; the SSE representation is emitted separately on the same URL."""

    id: int
    event: str
    # Persisted v1 rows stay exactly as before; P3 cancel/unknown rows are v2.
    data: JobEvent | JobEventV2


async def _authorize_job(
    jobs, job: Job, scope: AccessScope, *, write: bool
) -> None:
    if not isinstance(scope, AccessScope):
        raise PermissionDenied("manage job" if write else "read job")
    if job.kind == JobKind.IMPORT:
        payload = await jobs.payload(job.job_id)
        kb_id = payload.get("kb_id")
        if isinstance(kb_id, str) and kb_id:
            if write:
                require_kb_manage(scope, kb_id)
            else:
                require_kb_read(scope, kb_id)
        else:
            require_kb_admin(scope)
        return
    if job.kind in {JobKind.MODEL_INSTALL, JobKind.MODEL_VERIFY}:
        if not scope.can_manage_models:
            raise PermissionDenied("manage model jobs")
        return
    raise PermissionDenied("access job")


@router.get("/v1/jobs/{job_id}", response_model=Job)
async def get_job(job_id: str, container: ContainerDep, scope: ScopeDep) -> Job:
    services = await services_for(container)
    jobs = services.container.jobs
    assert jobs is not None
    job = await jobs.get(job_id)
    await _authorize_job(jobs, job, scope, write=False)
    return job


@router.get(
    "/v1/jobs/{job_id}/events",
    response_model=list[JobEventEnvelope],
    responses={
        200: {
            "description": "Persisted JSON replay, or SSE when Accept negotiates it",
            "content": {
                "application/json": {"schema": {
                    "type": "array", "items": {"$ref": "#/components/schemas/JobEventEnvelope"}
                }},
                "text/event-stream": {
                    "schema": {"type": "string"},
                    "description": "SSE replay of persisted events; Last-Event-ID resumes",
                },
            },
        }
    },
)
async def job_events(
    job_id: str,
    container: ContainerDep,
    scope: ScopeDep,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    accept: str | None = Header(default=None, alias="Accept"),
):
    """Persisted event replay as JSON, or SSE when negotiated."""
    services = await services_for(container)
    jobs = services.container.jobs
    assert jobs is not None
    job = await jobs.get(job_id)
    await _authorize_job(jobs, job, scope, write=False)
    after = _cursor(last_event_id)
    if accept and "text/event-stream" in accept.lower():
        async def stream():
            async for event in _live_events(jobs, job_id, after):
                if event is None:
                    # A heartbeat keeps intermediaries open without pretending
                    # to be job progress (§5.3).
                    yield ": keep-alive\n\n"
                    continue
                payload = event.model_dump(mode="json")
                # v1 stores a StrEnum member, v2 a literal string; reading
                # ``.value`` crashed the whole stream on a persisted v2 event.
                yield (
                    f"id: {event.seq}\n"
                    f"event: {_event_name(event)}\n"
                    f"data: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"
                )

        return StreamingResponse(stream(), media_type="text/event-stream")
    return [
        JobEventEnvelope(id=event.seq, event=_event_name(event), data=event)
        async for event in _all_events(jobs, job_id, after)
    ]


async def _all_events(jobs, job_id: str, after: int):
    """Page through the whole persisted stream so a terminal event is never cut."""
    cursor = after
    while True:
        batch = await jobs.read_events(job_id, cursor, 200)
        if not batch:
            return
        for event in batch:
            yield event
        cursor = batch[-1].seq
        if len(batch) < 200:
            return


#: Terminal job events: after one of these a replay has nothing left to watch.
_JOB_TERMINAL_EVENTS = frozenset(
    {"job.completed", "job.failed", "job.cancelled", "job.outcome_unknown"}
)


async def _live_events(jobs, job_id: str, after: int):
    """Replay persisted events, then follow the job until a terminal event.

    §4.6 requires subscription, heartbeat and resume for a *running* job. The
    earlier implementation paged the rows that existed at request time and
    closed, so every progress update and the final outcome after the first read
    were invisible. ``Last-Event-ID`` still resumes: the cursor is the sequence
    already delivered.
    """
    cursor = after
    idle_since = asyncio.get_running_loop().time()
    while True:
        batch = await jobs.read_events(job_id, cursor, 200)
        if batch:
            idle_since = asyncio.get_running_loop().time()
        for event in batch:
            cursor = event.seq
            yield event
            if _event_name(event) in _JOB_TERMINAL_EVENTS:
                return
        if len(batch) == 200:
            # A long backlog may still hide the terminal event in the next page.
            continue
        job = await jobs.get(job_id)
        if job.state in {
            JobState.SUCCEEDED,
            JobState.FAILED,
            JobState.CANCELLED,
            JobState.OUTCOME_UNKNOWN,
        }:
            # The row is terminal. Drain once more, then finish rather than
            # holding a subscription that can never produce another event.
            remaining = await jobs.read_events(job_id, cursor, 200)
            if not remaining:
                return
            continue
        # A heartbeat is an *idle* signal, not a poll result: emitting one per
        # 0.1s poll flooded an idle connection with comments and multiplied the
        # SQLite reads for every subscriber (review N6). Only a connection that
        # has been quiet for the idle window gets one.
        if asyncio.get_running_loop().time() - idle_since >= JOB_SSE_IDLE_SECONDS:
            idle_since = asyncio.get_running_loop().time()
            yield None  # heartbeat tick; the route renders it as an SSE comment
        await asyncio.sleep(JOB_SSE_POLL_SECONDS)


@router.post("/v1/jobs/{job_id}/cancel", response_model=Job)
async def cancel_job(job_id: str, container: ContainerDep, scope: ScopeDep) -> Job:
    """Request cancellation without lying about work that is still running.

    A queued job has not written anything, so it becomes ``cancelled`` at once.
    A running job only enters ``cancel_requested``; the worker confirms the
    terminal state at its next safe point, because it may hold a transaction
    mid-write. Claiming ``cancelled`` here could hide a snapshot that later
    becomes active.
    """
    services = await services_for(container)
    jobs = services.container.jobs
    assert jobs is not None
    job = await jobs.get(job_id)
    await _authorize_job(jobs, job, scope, write=True)
    if job.state == JobState.CANCEL_REQUESTED:
        return job
    if job.state == JobState.QUEUED:
        cancelled = await jobs.update(
            job.model_copy(update={"state": JobState.CANCELLED}), job.revision
        )
        await jobs.append_event(
            job_id, JobEvent(job_id=job_id, seq=1, event="job.cancelled")
        )
        return cancelled
    if job.state != JobState.RUNNING:
        raise Conflict("a queued or running job", f"state {job.state.value}")
    requested = await jobs.update(
        job.model_copy(update={"state": JobState.CANCEL_REQUESTED}), job.revision
    )
    # New lifecycle states use the v2 event vocabulary; v1 readers keep working.
    await jobs.append_event(
        job_id,
        JobEventV2(
            job_id=job_id, seq=1, event="job.cancel_requested",
            progress=job.progress,
            phase="cancel_requested",
            diagnostic="cancellation requested; waiting for the worker to stop",
        ),
    )
    return requested


@router.post("/v1/jobs/{job_id}/resume", response_model=Job, status_code=202)
async def resume_job(
    job_id: str,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> Job:
    """Continue an install whose outcome is unknown after a worker or cancel.

    Ollama exposes no transfer-status endpoint, so the only safe continuation is:
    reconcile against the runtime catalog, and if the model is already present
    mark the old job completed; otherwise issue a new pull. Ollama's pull skips
    content-addressed blobs it already holds, so the new pull continues from the
    missing layers instead of re-downloading finished ones. A job whose outcome
    is not ``outcome_unknown`` cannot be resumed.
    """
    del principal
    services = await services_for(container)
    if not isinstance(scope, AccessScope) or not scope.can_manage_models:
        raise PermissionDenied("resume model install")
    jobs = services.container.jobs
    models = services.models
    assert jobs is not None
    if models is None:
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable("no model runtime is configured")
    job = await jobs.get(job_id)
    await _authorize_job(jobs, job, scope, write=True)
    if job.kind != JobKind.MODEL_INSTALL:
        raise Conflict("an install job", f"kind {job.kind.value}")
    if job.state != JobState.OUTCOME_UNKNOWN:
        raise Conflict("an unresolved install job", f"state {job.state.value}")
    payload = await jobs.payload(job_id)
    handle = TransferHandle(
        handle_id=str(payload.get("handle_id", "")),
        target_id=str(payload.get("target_id", "")),
        model_ref=str(payload.get("model_ref", "")),
    )
    state = await models.reconcile_install(handle)
    if state.phase == "completed" and not state.outcome_unknown:
        # Catalog presence alone is not proof the bytes are the ones the
        # operator confirmed. Re-read the full identity and compare it to the
        # persisted preview before persisting the model or claiming success.
        try:
            observed = await models.inspect_model(handle.model_ref, handle.target_id)
        except Exception as error:
            raise Conflict(
                "a reconcilable model identity",
                f"the runtime could not confirm the model: {error}",
            ) from error
        drift = await _install_identity_drift(models, payload, observed)
        if drift is not None:
            failed = await jobs.update_with_event(
                job.model_copy(
                    update={
                        "state": JobState.FAILED,
                        "progress": 1.0,
                        "error_code": "MODEL_CHANGED",
                    }
                ),
                job.revision,
                JobEventV2(
                    job_id=job_id,
                    seq=1,
                    event="job.failed",
                    progress=1.0,
                    diagnostic=drift,
                ),
            )
            return failed
        completed = await jobs.update_with_event(
            job.model_copy(
                update={"state": JobState.SUCCEEDED, "progress": 1.0, "error_code": None}
            ),
            job.revision,
            JobEventV2(
                job_id=job_id,
                seq=1,
                event="job.completed",
                progress=1.0,
                diagnostic="reconciled: the model is present in the runtime catalog",
            ),
        )
        return completed
    plan = InstallPlan(
        preview_id=str(payload.get("preview_id", "")),
        target_id=handle.target_id,
        model_ref=handle.model_ref,
    )
    resumed = await models.resume_install(plan, state)
    replacement = await jobs.enqueue(
        JobCommand(
            kind=JobKind.MODEL_INSTALL,
            payload={
                **payload,
                "handle_id": resumed.handle_id,
                "resumed_from": job_id,
            },
            # The resumed pull is the same target/model work: it must also merge
            # with any other live install for that pair instead of racing it.
            dedupe_key=f"{handle.target_id}\x1f{handle.model_ref}",
        ),
        f"install-resume-{job_id}",
    )
    await jobs.update_with_event(
        job.model_copy(update={"state": JobState.CANCELLED, "error_code": None}),
        job.revision,
        JobEventV2(
            job_id=job_id,
            seq=1,
            event="job.cancelled",
            diagnostic=f"superseded by resumed install {replacement.job_id}",
        ),
    )
    return replacement


@router.post("/v1/widget/tickets", response_model=WidgetTicket, status_code=201)
async def issue_ticket(
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> WidgetTicket:
    """Mint a short-lived ticket bound to the caller's already-authorized scope.

    The ticket never widens permissions: it lists the server-derived KB and
    profile sets only, expires quickly, and carries no provider URL or secret.
    Issuing it is a real operation when the database is open; it does not probe
    or call any model runtime.
    """
    services = await services_for(container)
    del services
    if not isinstance(scope, AccessScope):
        raise ValidationFailed([ErrorDetail(field="scope", reason="is not server-derived")])
    now = utc_now()
    return WidgetTicket(
        ticket=f"widget_{uuid.uuid4().hex}",
        expires_at=now + timedelta(minutes=WIDGET_TICKET_MINUTES),
        kb_ids=list(scope.kb_ids),
        session_id=None,
        profile_ids=list(scope.allowed_profile_ids),
    )


WIDGET_TICKET_MINUTES = 15

#: Follow-up poll interval for a live job stream; small enough to feel live,
#: large enough not to hammer SQLite once per request loop.
JOB_SSE_POLL_SECONDS = 0.1
#: An idle job stream emits a comment only after this long without an event,
#: matching the answer stream's keep-alive semantics (plan §5.3).
JOB_SSE_IDLE_SECONDS = 15.0
#: SQLite signed 64-bit integer upper bound for event sequence cursors.
_MAX_EVENT_SEQ = (1 << 63) - 1


def _event_name(event: JobEvent | JobEventV2) -> str:
    """v1 uses a StrEnum member; v2 stores the literal string."""
    name = event.event
    return name.value if hasattr(name, "value") else str(name)


def _cursor(value: str | None) -> int:
    if value is None:
        return 0
    try:
        cursor = int(value)
    except ValueError as exc:
        raise ValidationFailed(
            [ErrorDetail(field="Last-Event-ID", reason="must be an integer sequence")]
        ) from exc
    if cursor < 0 or cursor > _MAX_EVENT_SEQ:
        raise ValidationFailed(
            [
                ErrorDetail(
                    field="Last-Event-ID",
                    reason=(
                        "must not be negative"
                        if cursor < 0
                        else f"must not exceed {_MAX_EVENT_SEQ}"
                    ),
                )
            ]
        )
    return cursor


__all__ = ["router"]
