"""A1 fail-closed placeholders and remaining wiring branches."""

from __future__ import annotations

import asyncio

import pytest

from qa_contracts.errors import FeatureNotImplemented
from qa_contracts.models import AccessScope, InferencePolicy
from qa_service import business


def test_unavailable_adapters_raise_instead_of_returning_empty_results() -> None:
    async def drain() -> None:
        async for _ in business._UnavailableGenerator().stream(object(), object()):
            pass

    with pytest.raises(FeatureNotImplemented):
        asyncio.run(drain())

    from qa_contracts.answers import GenerationRequest

    request = GenerationRequest(
        generation_id="g",
        answer_id="a",
        session_id="s",
        scope_revision=0,
        inference_revision=0,
        binding_id="b",
        question="q",
        prompt="p",
    )
    with pytest.raises(FeatureNotImplemented):
        asyncio.run(business._UnavailableTokenCounter().count(request, object()))
    with pytest.raises(FeatureNotImplemented):
        asyncio.run(business._UnavailableSupportChecker().check("s", [], object()))


def test_container_access_is_a_server_scope_with_no_grants(tmp_path) -> None:
    from qa_service.container import build_container
    from qa_service.settings import Settings

    container = build_container(Settings(mode="operational", data_dir=tmp_path / "var"))
    scope = business.container_access(container)
    assert isinstance(scope, AccessScope)
    assert scope.kb_ids == [] and scope.can_manage_kb is False
    assert scope.allowed_policies == [InferencePolicy.LOCAL_ONLY]


def test_profile_from_settings_requires_explicit_chunking(tmp_path) -> None:
    from qa_service.container import build_container
    from qa_service.settings import ChunkingSettings, Settings

    unset = build_container(Settings(mode="operational", data_dir=tmp_path / "a"))
    assert business._profile_from_settings(unset) is None
    configured = build_container(
        Settings(
            mode="operational",
            data_dir=tmp_path / "b",
            chunking=ChunkingSettings(target_tokens=10, overlap_tokens=2),
        )
    )
    profile = business._profile_from_settings(configured)
    assert profile is not None
    assert (profile.target_tokens, profile.overlap_tokens) == (10, 2)
