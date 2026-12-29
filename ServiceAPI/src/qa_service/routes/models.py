"""Model discovery, profile, install and session-inference routes.

These are A2 semantics with A1 route wiring. Discovery must never accept a
client-supplied URL or path, so the request DTO has no such field and
``extra="forbid"`` rejects the attempt. Runtime work happens only when a model
runtime is configured; without one these routes return 503, never a fake 200.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Header, Query

from qa_contracts.base import Page, utc_now
from qa_contracts.errors import (
    Conflict,
    ErrorDetail,
    FeatureNotImplemented,
    PermissionDenied,
    ProviderUnavailable,
    ValidationFailed,
)
from qa_contracts.models import (
    AccessScope,
    DiscoveryReport,
    DiscoveryRequest,
    InferenceProfile,
    InstallConfirmation,
    InstallPreview,
    InstallRequest,
    ModelCapabilities,
    ModelQuery,
    ModelRef,
    Presence,
    ProfileSummary,
    PutInferenceProfile,
    RuntimeCapability,
    RuntimeStatus,
    SessionInference,
    UpdateSessionInference,
    VerifyModelRequest,
)
from qa_contracts.operations import (
    Job,
    JobCommand,
    JobEvent,
    JobFileDiagnostic,
    JobKind,
    JobState,
)

from ..deps import ContainerDep, PrincipalDep, ScopeDep, services_for
from ..worker import LEASE_SECONDS


async def _model_services(container: ContainerDep):
    services = await services_for(container)
    if services.models is None:
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable(
            "no runtime endpoint is configured on this server: start through"
            " `python scripts/run.py up` (loads .env and probes"
            " http://127.0.0.1:11434), or export QA_RUNTIME_TARGETS and"
            " QA_RUNTIME_ENDPOINTS or QA_EXTERNAL_MODEL_ENDPOINT before starting qa-api"
        )
    return services.models

router = APIRouter(tags=["models"])


def _required_key(value: str) -> str:
    if not value.strip():
        raise ValidationFailed([ErrorDetail(field="Idempotency-Key", reason="must not be empty")])
    return value


@router.get("/v1/models/capabilities", response_model=ModelCapabilities)
async def model_capabilities(
    container: ContainerDep, principal: PrincipalDep
) -> ModelCapabilities:
    del principal
    # Capabilities describe what this server has actually observed, not a fixed
    # scaffold table: versions come from persisted discovery, and install is
    # present only because preview/confirm/pull are wired in this build.
    observed: dict[str, RuntimeStatus] = {}
    if container.settings.mode == "operational":
        if not container.opened:
            try:
                await services_for(container)
            except (FeatureNotImplemented, ProviderUnavailable):
                pass
        if container.model_repository is not None and container.opened:
            for status in await container.model_repository.list_runtimes():
                observed[status.target_id] = status
    runtimes = []
    for target in container.settings.runtime_targets:
        if not target.configured:
            continue
        status = observed.get(target.target_id)
        runtimes.append(
            RuntimeCapability(
                kind=target.kind,
                verified_versions=(
                    [status.version] if status is not None and status.version else []
                ),
                supports_list=Presence.PRESENT,
                supports_stream=Presence.PRESENT,
                supports_embed=Presence.PRESENT,
                supports_install=Presence.PRESENT,
                # Cancellation stays outcome_unknown unless the runtime confirms
                # it; resume re-issues the content-addressed pull, which
                # continues from missing blobs (Ollama's own semantics).
                supports_cancel=Presence.UNKNOWN,
                supports_resume=Presence.PRESENT,
            )
        )
    providers = list(container.settings.external_providers)
    if container.settings.legacy_provider is not None:
        providers.append(container.settings.legacy_provider)
    for provider in providers:
        runtimes.append(
            RuntimeCapability(
                kind=provider.target().kind,
                target_id=provider.target_id,
                supports_list=Presence.PRESENT,
                supports_stream=Presence.PRESENT,
                supports_embed=(
                    Presence.PRESENT if provider.embedding_revisions else Presence.ABSENT
                ),
                supports_install=Presence.ABSENT,
                supports_cancel=Presence.ABSENT,
                supports_resume=Presence.ABSENT,
            )
        )
    return ModelCapabilities(
        mode="operational" if container.settings.mode == "operational" else "scaffold",
        runtimes=runtimes,
        install_requires_confirmation=True,
    )


@router.post("/v1/models/discovery", response_model=DiscoveryReport, status_code=202)
async def discover_runtimes(
    body: DiscoveryRequest,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> DiscoveryReport:
    del principal
    models = await _model_services(container)
    return await models.discover(body, scope)


@router.get("/v1/models/runtimes", response_model=list[RuntimeStatus])
async def list_runtimes(
    container: ContainerDep, principal: PrincipalDep
) -> list[RuntimeStatus]:
    del principal
    models = await _model_services(container)
    return await models.list_runtimes()


@router.get("/v1/models", response_model=Page[ModelRef])
async def list_models(
    query: Annotated[ModelQuery, Query()],
    container: ContainerDep,
    principal: PrincipalDep,
) -> Page[ModelRef]:
    del principal
    models = await _model_services(container)
    return await models.list_models(query)


@router.post("/v1/models/{model_id:path}/verifications", response_model=Job, status_code=202)
async def verify_model(
    model_id: str,
    body: VerifyModelRequest,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
) -> Job:
    del principal
    key = _required_key(idempotency_key)
    models = await _model_services(container)
    # Authorize BEFORE consulting idempotency or enqueueing a durable job so an
    # unprivileged caller can never enqueue a job for qa-worker or replay one.
    await models.authorize_verify(model_id, scope)
    jobs = container.jobs
    assert jobs is not None
    requested = {"model_id": model_id, "roles": [role.value for role in body.roles]}
    inline_worker = f"inline-verify-{uuid.uuid4().hex}"
    lease_until = utc_now() + timedelta(seconds=LEASE_SECONDS)

    async def _reserve_claimed_job() -> tuple[Job, bool]:
        existing = await jobs.find_by_idempotency(JobKind.MODEL_VERIFY.value, key)
        if existing is not None:
            recorded = await jobs.payload(existing.job_id)
            if recorded != requested:
                raise Conflict(
                    f"idempotency key {key} for a different verification",
                    f"recorded request {recorded}",
                )
            return existing, False
        enqueued = await jobs.enqueue(
            JobCommand(
                kind=JobKind.MODEL_VERIFY,
                payload=requested,
                idempotency_key=key,
            ),
            f"verify-{uuid.uuid4().hex}",
        )
        claimed = await jobs.update(
            enqueued.model_copy(
                update={
                    "state": JobState.RUNNING,
                    "worker_id": inline_worker,
                    "lease_until": lease_until,
                }
            ),
            enqueued.revision,
        )
        return claimed, True

    if container.store is not None:
        async with container.store.transaction():
            job, should_run = await _reserve_claimed_job()
    else:
        job, should_run = await _reserve_claimed_job()
    if not should_run:
        return job

    try:
        verification = await models.verify_model(model_id, body.roles, scope)
    except Exception:
        try:
            await jobs.update_with_event(
                job.model_copy(
                    update={
                        "state": JobState.FAILED,
                        "progress": 1.0,
                        "worker_id": None,
                        "lease_until": None,
                        "error_code": "VERIFICATION_FAILED",
                    }
                ),
                job.revision,
                JobEvent(
                    job_id=job.job_id,
                    seq=1,
                    event="job.failed",
                    progress=1.0,
                    diagnostic="role verification failed unexpectedly",
                ),
                worker_id=inline_worker,
            )
        except Exception:
            pass
        raise

    state = JobState.SUCCEEDED if not verification.failed_roles else JobState.FAILED
    # The terminal state and its event are persisted together: before this, a
    # successful verification wrote only the row, so an events subscriber saw
    # an empty stream for a job that had clearly finished.
    terminal_event = JobEvent(
        job_id=job.job_id,
        seq=1,
        event="job.completed" if state == JobState.SUCCEEDED else "job.failed",
        progress=1.0,
        diagnostic=(
            None
            if state == JobState.SUCCEEDED
            else "role verification failed: "
            + ", ".join(role.value for role in verification.failed_roles)
        ),
    )
    try:
        return await jobs.update_with_event(
            job.model_copy(
                update={
                    "state": state,
                    "progress": 1.0,
                    "worker_id": None,
                    "lease_until": None,
                    "diagnostics": [
                        JobFileDiagnostic(
                            relative_path=role.value,
                            status="failed",
                            message="role verification failed",
                        )
                        for role in verification.failed_roles
                    ]
                    + [
                        JobFileDiagnostic(
                            relative_path=role.value,
                            status="skipped",
                            message=(
                                "served by a deterministic local adapter; no runtime"
                                " probe is needed or possible"
                            ),
                        )
                        for role in verification.locally_adapted_roles
                    ],
                }
            ),
            job.revision,
            terminal_event,
            worker_id=inline_worker,
        )
    except Conflict:
        current = await jobs.get(job.job_id)
        if (
            current.state == JobState.CANCEL_REQUESTED
            and current.worker_id == inline_worker
        ):
            return await jobs.update_with_event(
                current.model_copy(
                    update={
                        "state": JobState.CANCELLED,
                        "worker_id": None,
                        "lease_until": None,
                    }
                ),
                current.revision,
                JobEvent(
                    job_id=job.job_id,
                    seq=1,
                    event="job.cancelled",
                    diagnostic="verification cancelled",
                ),
                worker_id=inline_worker,
            )
        raise


@router.get("/v1/models/{model_id:path}", response_model=ModelRef)
async def get_model(
    model_id: str, container: ContainerDep, principal: PrincipalDep
) -> ModelRef:
    del principal
    models = await _model_services(container)
    return await models.get_model(model_id)


@router.get("/v1/inference-profiles", response_model=Page[ProfileSummary])
async def list_profiles(
    container: ContainerDep, principal: PrincipalDep, scope: ScopeDep
) -> Page[ProfileSummary]:
    del principal
    models = await _model_services(container)
    return Page(items=await models.list_profiles(scope))


@router.post("/v1/inference-profiles", response_model=InferenceProfile, status_code=201)
async def create_profile(
    body: PutInferenceProfile,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> InferenceProfile:
    del principal
    models = await _model_services(container)
    return await models.put_profile(body, scope)


@router.get("/v1/inference-profiles/{profile_id}", response_model=InferenceProfile)
async def get_profile(
    profile_id: str,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
    revision: str | None = None,
) -> InferenceProfile:
    del principal
    models = await _model_services(container)
    if not isinstance(scope, AccessScope) or (
        not scope.can_manage_models and profile_id not in scope.allowed_profile_ids
    ):
        raise PermissionDenied("read inference profile")
    return await models.get_profile(profile_id, revision)


@router.put("/v1/inference-profiles/{profile_id}", response_model=InferenceProfile)
async def update_profile(
    profile_id: str,
    body: PutInferenceProfile,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> InferenceProfile:
    del principal
    if body.profile_id is not None and body.profile_id != profile_id:
        raise ValidationFailed([ErrorDetail(field="profile_id", reason="must match the URL")])
    models = await _model_services(container)
    return await models.put_profile(body, scope, profile_id)


@router.post("/v1/inference-profiles/{profile_id}/disable", response_model=InferenceProfile)
async def disable_profile(
    profile_id: str,
    body: PutInferenceProfile,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> InferenceProfile:
    del principal
    models = await _model_services(container)
    if body.expected_revision is None:
        raise ValidationFailed(
            [ErrorDetail(field="expected_revision", reason="is required to disable")]
        )
    return await models.disable_profile(profile_id, body.expected_revision, scope)


@router.get("/v1/sessions/{session_id}/inference", response_model=SessionInference)
async def get_session_inference(
    session_id: str, container: ContainerDep, principal: PrincipalDep
) -> SessionInference:
    services = await services_for(container)
    assert services.conversations is not None
    return await services.conversations.get_inference(session_id, principal)


@router.patch("/v1/sessions/{session_id}/inference", response_model=SessionInference)
async def update_session_inference(
    session_id: str,
    body: UpdateSessionInference,
    container: ContainerDep,
    principal: PrincipalDep,
) -> SessionInference:
    services = await services_for(container)
    assert services.conversations is not None
    return await services.conversations.update_inference(session_id, body, principal)


@router.post("/v1/model-installs/preview", response_model=InstallPreview, status_code=202)
async def preview_install(
    body: InstallRequest,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
) -> InstallPreview:
    del principal
    models = await _model_services(container)
    return await models.preview_install(body, scope)


@router.post("/v1/model-installs", response_model=Job, status_code=202)
async def confirm_install(
    body: InstallConfirmation,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
) -> Job:
    key = _required_key(idempotency_key)
    models = await _model_services(container)
    return await models.confirm_install(
        body, scope, principal_id=principal.principal_id, idempotency_key=key
    )
