"""Source-root, source and version routes (A1 owner)."""

from __future__ import annotations

from fastapi import APIRouter

from qa_contracts.errors import ErrorDetail, ValidationFailed
from qa_contracts.knowledge import (
    PublishRequest,
    RollbackRequest,
    Snapshot,
    Source,
    SourceManifest,
    VersionDiff,
    WatchState,
)

from ..business import source_root
from ..deps import (
    ContainerDep,
    ScopeDep,
    ensure_kb,
    require_kb_admin,
    require_kb_manage,
    require_kb_read,
    services_for,
)

router = APIRouter(tags=["sources"])


@router.get("/v1/source-roots")
async def list_roots(container: ContainerDep, scope: ScopeDep) -> list[str]:
    await services_for(container)
    require_kb_admin(scope)
    return sorted(container.settings.source_roots)


@router.post("/v1/source-roots/{root_id}/scan", response_model=SourceManifest, status_code=202)
async def scan_source(
    root_id: str, container: ContainerDep, scope: ScopeDep
) -> SourceManifest:
    await services_for(container)
    require_kb_admin(scope)
    return await source_root(container, root_id).scan()


@router.post("/v1/kbs/{kb_id}/sources", response_model=Source, status_code=201)
async def create_source(
    kb_id: str, body: Source, container: ContainerDep, scope: ScopeDep
) -> Source:
    if body.kb_id != kb_id:
        raise ValidationFailed([ErrorDetail(field="kb_id", reason="must match the URL")])
    await ensure_kb(container, kb_id)
    require_kb_manage(scope, kb_id)
    services = await services_for(container)
    return await services.sources.register(body)


@router.get("/v1/kbs/{kb_id}/sources", response_model=list[Source])
async def list_sources(kb_id: str, container: ContainerDep, scope: ScopeDep) -> list[Source]:
    await ensure_kb(container, kb_id)
    require_kb_read(scope, kb_id)
    services = await services_for(container)
    return await services.sources.list(kb_id)


@router.get("/v1/sources/{source_id}", response_model=Source)
async def get_source(source_id: str, container: ContainerDep, scope: ScopeDep) -> Source:
    services = await services_for(container)
    source = await services.sources.get(source_id)
    require_kb_read(scope, source.kb_id)
    return source


@router.get("/v1/sources/{source_id}/watch-state", response_model=WatchState)
async def watch_state(source_id: str, container: ContainerDep, scope: ScopeDep) -> WatchState:
    from kb_management.parsers import SUPPORTED_EXTENSIONS

    services = await services_for(container)
    source = await services.sources.get(source_id)
    require_kb_read(scope, source.kb_id)
    if source.kind != "upload":
        raise ValidationFailed([ErrorDetail(field="source_id", reason="upload source required")])
    assert container.sources is not None
    manifest = await container.sources.get_active_manifest(source_id)
    revisions = await container.sources.get_baseline_revisions(source_id)
    return WatchState(
        extensions=list(SUPPORTED_EXTENSIONS),
        digests={} if manifest is None else {
            file.relative_path: file.digest for file in manifest.files
        },
        revisions=revisions,
    )


@router.patch("/v1/sources/{source_id}", response_model=Source)
async def update_source(
    source_id: str, body: Source, container: ContainerDep, scope: ScopeDep
) -> Source:
    # Resolve the services first: in scaffold mode the feature gate must answer
    # 501 before any authorization decision, exactly like the other management
    # routes. Checking access first turned scaffold into a misleading 403.
    services = await services_for(container)
    existing = await services.sources.get(source_id)
    require_kb_manage(scope, existing.kb_id)
    await ensure_kb(container, body.kb_id)
    require_kb_manage(scope, body.kb_id)
    return await services.sources.update(source_id, body)


@router.delete("/v1/sources/{source_id}", status_code=204)
async def delete_source(source_id: str, container: ContainerDep, scope: ScopeDep) -> None:
    services = await services_for(container)
    source = await services.sources.get(source_id)
    require_kb_manage(scope, source.kb_id)
    await services.sources.remove(source_id)


@router.get("/v1/kbs/{kb_id}/versions", response_model=list[Snapshot])
async def list_versions(kb_id: str, container: ContainerDep, scope: ScopeDep) -> list[Snapshot]:
    await ensure_kb(container, kb_id)
    require_kb_read(scope, kb_id)
    services = await services_for(container)
    return await services.versions.list(kb_id)


@router.get("/v1/versions/{version_id}", response_model=Snapshot)
async def get_version(version_id: str, container: ContainerDep, scope: ScopeDep) -> Snapshot:
    services = await services_for(container)
    snapshot = await services.versions.get(version_id)
    require_kb_read(scope, snapshot.kb_id)
    return snapshot


@router.get("/v1/kbs/{kb_id}/version-diff", response_model=VersionDiff)
async def diff_versions(
    kb_id: str, left: str, right: str, container: ContainerDep, scope: ScopeDep
) -> VersionDiff:
    await ensure_kb(container, kb_id)
    require_kb_read(scope, kb_id)
    services = await services_for(container)
    versions = await services.versions.list(kb_id)
    version_ids = {snapshot.version_id for snapshot in versions}
    if left not in version_ids:
        raise ValidationFailed(
            [ErrorDetail(field="left", reason="version does not belong to the URL knowledge base")]
        )
    if right not in version_ids:
        raise ValidationFailed(
            [ErrorDetail(field="right", reason="version does not belong to the URL knowledge base")]
        )
    difference = await services.versions.diff(left, right)
    return VersionDiff(
        left=difference.left, right=difference.right,
        added=difference.added, modified=difference.modified, removed=difference.removed,
    )


@router.post("/v1/versions/{version_id}/publish", response_model=Snapshot)
async def publish_version(
    version_id: str, body: PublishRequest, container: ContainerDep, scope: ScopeDep
) -> Snapshot:
    services = await services_for(container)
    snapshot = await services.versions.get(version_id)
    require_kb_manage(scope, snapshot.kb_id)
    return await services.versions.publish(version_id, body.expected_active_version_id)


@router.post("/v1/kbs/{kb_id}/rollback", response_model=Snapshot)
async def rollback_version(
    kb_id: str, body: RollbackRequest, container: ContainerDep, scope: ScopeDep
) -> Snapshot:
    await ensure_kb(container, kb_id)
    require_kb_manage(scope, kb_id)
    services = await services_for(container)
    return await services.versions.rollback(
        kb_id, body.target_version_id, body.expected_active_version_id
    )


__all__ = ["router"]
