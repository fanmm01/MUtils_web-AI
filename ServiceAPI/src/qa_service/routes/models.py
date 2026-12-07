"""Model discovery, profile, install and session-inference routes.

These are A2 semantics with A1 route wiring. Discovery must never accept a
client-supplied URL or path, so the request DTO has no such field and
``extra="forbid"`` rejects the attempt. Runtime work happens only when a model
runtime is configured; without one these routes return 503, never a fake 200.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, Query

from qa_contracts.base import Page
from qa_contracts.errors import ErrorDetail, ValidationFailed
from qa_contracts.models import (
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
from qa_contracts.operations import Job

from ..deps import ContainerDep, PrincipalDep, ScopeDep, services_for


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


@router.get("/v1/models/{model_id}", response_model=ModelRef)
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
    revision: str | None = None,
) -> InferenceProfile:
    del principal
    models = await _model_services(container)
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


@router.post("/v1/models/{model_id}/verifications", response_model=Job, status_code=202)
async def verify_model(
    model_id: str,
    body: VerifyModelRequest,
    container: ContainerDep,
    principal: PrincipalDep,
    scope: ScopeDep,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
) -> Job:
    del principal
    from qa_contracts.errors import Conflict
    from qa_contracts.operations import (
        JobCommand,
        JobEvent,
        JobFileDiagnostic,
        JobKind,
        JobState,
    )

    key = _required_key(idempotency_key)
    models = await _model_services(container)
    jobs = container.jobs
    assert jobs is not None
    requested = {"model_id": model_id, "roles": [role.value for role in body.roles]}
    # A reused key must replay the recorded verification, never silently verify
    # a different model/role set under the first key. Both payloads are compared
    # before any runtime call happens.
    existing = await jobs.find_by_idempotency(JobKind.MODEL_VERIFY.value, key)
    if existing is not None:
        recorded = await jobs.payload(existing.job_id)
        if recorded != requested:
            raise Conflict(
                f"idempotency key {key} for a different verification",
                f"recorded request {recorded}",
            )
        return existing
    job = await jobs.enqueue(
        JobCommand(
            kind=JobKind.MODEL_VERIFY,
            payload=requested,
            idempotency_key=key,
        ),
        f"verify-{model_id}-{key}",
    )
    verification = await models.verify_model(model_id, body.roles, scope)
    state = JobState.SUCCEEDED if not verification.failed_roles else JobState.FAILED
    # The terminal state and its event are persisted together: before this, a
    # successful verification wrote only the row, so an events subscriber saw
    # an empty stream for a job that had clearly finished.
    terminal_event = (
        JobEvent(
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
    )
    return await jobs.update_with_event(
        job.model_copy(
            update={
                "state": state,
                "progress": 1.0,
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
    )
