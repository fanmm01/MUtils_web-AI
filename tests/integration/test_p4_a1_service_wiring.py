"""A1 service-assembly and dependency edges.

The composition root decides whether a request gets a real implementation or an
honest 501/503. These tests drive those decisions directly so a missing database,
scaffold mode or unconfigured vector profile can never turn into fake success.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from qa_contracts.errors import (
    FeatureNotImplemented,
    ProviderUnavailable,
    ValidationFailed,
)
from qa_contracts.knowledge import ChunkProfile
from qa_infrastructure.sqlite import SQLiteStore
from qa_service import business, deps
from qa_service.app import create_app
from qa_service.business import ContentRebuilder, require_services, services, source_root
from qa_service.container import (
    build_container,
    close_container,
    migrate_container,
    open_container,
)
from qa_service.settings import ChunkingSettings, Settings, VectorSettings


def _settings(tmp_path: Path, **updates) -> Settings:
    values = {
        "mode": "operational",
        "data_dir": tmp_path / "var",
        "chunking": ChunkingSettings(target_tokens=120, overlap_tokens=20),
    }
    values.update(updates)
    return Settings(**values)


async def test_services_refuse_without_a_migrated_database(tmp_path: Path) -> None:
    container = build_container(_settings(tmp_path))
    with pytest.raises(ProviderUnavailable, match="not initialized"):
        await services(container)

    store = container.store
    assert store is not None
    await store.migrate("head")
    assert container.opened is False
    bundle = await services(container)
    try:
        assert container.opened is True
        assert bundle.feedback is not None
        assert bundle.conversations is not None
        assert bundle.models is None
    finally:
        await store.close()


async def test_scaffold_mode_and_missing_container_are_honest(tmp_path: Path) -> None:
    container = build_container(_settings(tmp_path, mode="scaffold"))
    with pytest.raises(FeatureNotImplemented):
        await require_services(container)

    empty = build_container(_settings(tmp_path))
    empty.store = None
    with pytest.raises(ProviderUnavailable, match="was not built"):
        await require_services(empty)


async def test_container_lifecycle_paths(tmp_path: Path) -> None:
    container = build_container(_settings(tmp_path))
    store = container.store
    container.store = None
    with pytest.raises(RuntimeError, match="was not built"):
        await migrate_container(container)
    with pytest.raises(RuntimeError, match="was not built"):
        await open_container(container)
    container.store = store

    applied = await migrate_container(container)
    assert applied
    await open_container(container)
    try:
        assert container.opened
        assert container.revision_evidence_reader is not None
    finally:
        await container.store.close()  # type: ignore[union-attr]
    assert container.opened is False
    close_container(container)
    assert container._closed is True
    close_container(container)  # idempotent, never opens a new connection


def test_close_container_outside_a_running_loop(tmp_path: Path) -> None:
    """A synchronous shutdown path (no request loop) must actually close it."""
    container = build_container(_settings(tmp_path))
    asyncio.run(migrate_container(container))
    asyncio.run(open_container(container))
    assert container.store is not None and container.store.opened
    close_container(container)
    assert container.store.opened is False


async def test_service_assembly_survives_a_loop_without_a_vector_profile(tmp_path: Path) -> None:
    container = build_container(_settings(tmp_path))
    await migrate_container(container)
    await open_container(container)
    try:
        bundle = await services(
            container,
            chunk_profile=ChunkProfile(target_tokens=10, overlap_tokens=0),
        )
        assert bundle.qa is not None
        assert bundle.evidence_reader is not None
    finally:
        await container.store.close()  # type: ignore[union-attr]


def test_vector_settings_fail_closed_without_a_limit() -> None:
    with pytest.raises(ValueError, match="truncation_tokens"):
        assert VectorSettings(dimension=8, truncation_policy="truncate").configured
    assert VectorSettings().configured is False
    assert VectorSettings(dimension=8).configured is True
    assert VectorSettings(
        dimension=8, truncation_policy="truncate", truncation_tokens=16
    ).configured is True


def test_vector_wiring_without_a_runtime_or_embedder(tmp_path: Path) -> None:
    container = build_container(_settings(tmp_path, vector=VectorSettings(dimension=8)))
    wiring = business._vector_wiring(container, None, None)
    assert wiring.reader is None and wiring.builder_kwargs == {}
    wiring = business._vector_wiring(container, object(), object())
    assert wiring.reader is None


async def test_content_rebuilder_returns_none_without_a_builder() -> None:
    assert await ContentRebuilder(builder=None, snapshots=object()).request_build(
        "kb", reason="test"
    ) is None


def test_source_root_requires_a_configured_root(tmp_path: Path) -> None:
    container = build_container(_settings(tmp_path))
    with pytest.raises(ValidationFailed):
        source_root(container, "missing")


def test_dependencies_are_server_derived_and_scaffold_safe(tmp_path: Path) -> None:
    asyncio.run(SQLiteStore(tmp_path / "var" / "qa.sqlite3").migrate("head"))
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        assert client.get("/v1/kbs").status_code == 200
        request = type(
            "Request",
            (),
            {"app": app, "state": type("State", (), {"request_id": "rid"})()},
        )()
        principal = deps.get_principal(request)
        assert principal.is_admin and principal.principal_id == "local-operator"
        scope = asyncio.run(deps.scaffold_scope(request))
        assert scope.can_manage_kb and scope.allowed_policies
        assert deps.read_idempotency_key(
            type("R", (), {"headers": {"Idempotency-Key": "k"}})()
        ) == "k"

        response = type("R", (), {"headers": {}})()
        deps.echo_request_id(request, response)
        assert response.headers["X-Request-ID"] == "rid"


def test_dependency_maintenance_paths_fail_closed(tmp_path: Path) -> None:
    asyncio.run(SQLiteStore(tmp_path / "var" / "qa.sqlite3").migrate("head"))
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        assert client.get("/v1/kbs").status_code == 200
        container = app.state.container
        assert asyncio.run(deps._known_kb_ids(container)) == []
        # A closed store must not prevent scope construction.
        asyncio.run(container.store.close())
        request = type(
            "Request",
            (),
            {"app": app, "state": type("State", (), {"request_id": ""})()},
        )()
        scope = asyncio.run(deps.scaffold_scope(request))
        assert scope.principal_id == "local-operator"
