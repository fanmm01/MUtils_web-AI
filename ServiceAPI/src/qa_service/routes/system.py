"""Health, readiness and capability advertisement."""

from __future__ import annotations

from fastapi import APIRouter, Response

from qa_contracts.base import HTTP_SCHEMA_VERSION, ContractModel

from ..deps import ContainerDep

router = APIRouter(tags=["system"])


class Health(ContractModel):
    status: str
    mode: str
    schema_version: int = HTTP_SCHEMA_VERSION


class Readiness(ContractModel):
    ready: bool
    reason: str
    mode: str
    management_api_ready: bool | None = None
    retrieval_roles_ready: bool | None = None
    answer_roles_ready: bool | None = None


class CapabilitiesBody(ContractModel):
    mode: str
    schema_version: int = HTTP_SCHEMA_VERSION
    implemented: list[str]
    unimplemented: list[str]
    selection_limits: dict[str, int]


@router.get("/healthz", response_model=Health)
async def health(container: ContainerDep) -> Health:
    return Health(status="ok", mode=container.mode)


@router.get(
    "/readyz",
    response_model=Readiness,
    responses={503: {"model": Readiness, "description": "not all probes passed"}},
)
async def readiness(container: ContainerDep, response: Response) -> Readiness:
    # Each probe answers a different question; none is inferred from another.
    #   management: the database opened and A1 services can be built
    #   retrieval: published snapshots can be read (keyword index available)
    #   answer:     a runtime is present AND its generator role was verified
    management_ready = False
    if container.settings.mode == "operational":
        from ..business import services

        try:
            await services(container)
            management_ready = True
        except Exception:
            management_ready = False
    retrieval_ready: bool | None = None
    answer_ready: bool | None = None
    if management_ready and container.snapshots is not None:
        retrieval_ready = True
    model_service = container.model_runtime
    if model_service is not None:
        try:
            runtimes = await model_service.list_runtimes()
            present = any(item.running == "present" for item in runtimes)
            if present and container.model_repository is not None:
                # Running is not the same as being able to answer: require a
                # persisted generator verification, never assume one.
                verified = await container.model_repository.models_with_verified_role(
                    "generator"
                )
                answer_ready = bool(verified)
            else:
                answer_ready = False
        except Exception:
            answer_ready = False
    ready = bool(management_ready and retrieval_ready is True and answer_ready is True)
    # The HTTP status must agree with the body: a 503 with ``ready: true`` told
    # every load balancer the opposite of what the probe concluded.
    response.status_code = 200 if ready else 503
    return Readiness(
        ready=ready,
        reason=(
            "all readiness probes passed"
            if ready
            else "management/retrieval/answer readiness is not fully verified"
        ),
        mode=container.mode,
        management_api_ready=management_ready,
        retrieval_roles_ready=retrieval_ready,
        answer_roles_ready=answer_ready,
    )


@router.get("/v1/capabilities", response_model=CapabilitiesBody)
async def capabilities(container: ContainerDep) -> CapabilitiesBody:
    limits = container.settings.selection
    # Operational mode wires real A1 services (the database opens lazily on the
    # first business call), so advertise them. Scaffold mode keeps them at 501.
    if container.settings.mode == "operational":
        implemented = ["health", "readiness", "capabilities", *container.business_features]
        unimplemented = list(container.scaffold_features)
    else:
        implemented = ["health", "readiness", "capabilities"]
        unimplemented = [*container.business_features, *container.scaffold_features]
    return CapabilitiesBody(
        mode=container.mode,
        implemented=implemented,
        unimplemented=unimplemented,
        selection_limits={
            "max_candidate_kbs": limits.max_candidate_kbs,
            "max_selected_kbs": limits.max_selected_kbs,
            "per_kb_candidate_budget": limits.per_kb_candidate_budget,
            "probe_concurrency": limits.probe_concurrency,
            "probe_timeout_ms": limits.probe_timeout_ms,
        },
    )
