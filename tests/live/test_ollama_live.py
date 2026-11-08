"""Live Ollama adapter checks, gated by an explicit opt-in.

These are the only tests that talk to a real runtime. They are skipped unless
``QA_LIVE_OLLAMA=1`` so an ordinary test run never downloads weights or calls a
shared deployment. Run with an already-downloaded model:

    QA_LIVE_OLLAMA=1 QA_LIVE_EMBED_MODEL=bge-m3:latest \
      uv run --no-sync --all-packages pytest tests/live -q -m live_ollama

The generator test additionally needs a model small enough for the host's free
memory; it is skipped (not failed) when the runtime reports a load failure, so a
memory-constrained machine does not turn an environment limit into a false code
failure.
"""

from __future__ import annotations

import os

import pytest

from qa_contracts.answers import GenerationRequest
from qa_contracts.models import (
    AccessScope,
    ExecutionLocation,
    InferencePolicy,
    ModelIdentity,
    ModelQuery,
    ModelRole,
    RoleBinding,
    RuntimeKind,
    RuntimeTarget,
)
from qa_infrastructure.ollama import InferenceGuard, OllamaRuntime

_ENABLED = os.environ.get("QA_LIVE_OLLAMA") == "1"
_ENDPOINT = os.environ.get("QA_LIVE_OLLAMA_ENDPOINT", "http://127.0.0.1:11434")
_EMBED_MODEL = os.environ.get("QA_LIVE_EMBED_MODEL", "bge-m3:latest")
_GENERATE_MODEL = os.environ.get("QA_LIVE_GENERATE_MODEL", "qwen3:8b")

pytestmark = [
    pytest.mark.live_ollama,
    pytest.mark.skipif(not _ENABLED, reason="set QA_LIVE_OLLAMA=1 to run live runtime checks"),
]


def _target() -> RuntimeTarget:
    return RuntimeTarget(
        target_id="ollama-live",
        kind=RuntimeKind.OLLAMA,
        display_name="live",
        location=ExecutionLocation.LOCAL,
    )


@pytest.mark.asyncio
async def test_live_discovery_reports_present_and_resolves_digest() -> None:
    target = _target()
    runtime = OllamaRuntime(targets=[target], endpoints={target.target_id: _ENDPOINT})
    status = await runtime.probe(target)
    assert status.running == "present", status
    assert status.version

    models = await runtime.list_models(target, ModelQuery(limit=200))
    assert models, "the live runtime has no downloaded models"
    for model in models:
        # Ollama reports bare hex digests; the adapter must still resolve them.
        assert model.identity_status == "resolved" or model.digest is None
        assert model.installed == "present" and model.downloaded == "present"
        if model.exact_tag == _EMBED_MODEL:
            assert model.digest and model.digest.startswith("sha256:")


@pytest.mark.asyncio
async def test_live_embedding_matches_the_requested_profile_dimension() -> None:
    target = _target()
    runtime = OllamaRuntime(targets=[target], endpoints={target.target_id: _ENDPOINT})
    models = await runtime.list_models(target, ModelQuery(limit=200))
    model = next((item for item in models if item.exact_tag == _EMBED_MODEL), None)
    if model is None:
        pytest.skip(f"{_EMBED_MODEL} is not downloaded on this host")
    guard = InferenceGuard(
        targets=[target],
        runtime=runtime,
        access=AccessScope(
            principal_id="live",
            allowed_policies=[InferencePolicy.LOCAL_ONLY],
        ),
    )
    runtime.set_guard(guard)
    binding = RoleBinding(
        role=ModelRole.EMBEDDER,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=ModelIdentity(
            model_id=model.model_id,
            exact_tag=model.exact_tag,
            digest=model.digest,
            identity_status=model.identity_status,
            runtime_target_id=target.target_id,
        ),
        location=ExecutionLocation.LOCAL,
        runtime_target_id=target.target_id,
    )
    vectors = await runtime.embed(model.exact_tag, ["安装步骤"], binding, dimensions=8)
    assert len(vectors) == 1 and len(vectors[0]) == 8
    assert all(isinstance(value, float) for value in vectors[0])


@pytest.mark.asyncio
async def test_live_generation_streams_or_skips_on_memory_pressure() -> None:
    target = _target()
    runtime = OllamaRuntime(targets=[target], endpoints={target.target_id: _ENDPOINT})
    models = await runtime.list_models(target, ModelQuery(limit=200))
    model = next((item for item in models if item.exact_tag == _GENERATE_MODEL), None)
    if model is None:
        pytest.skip(f"{_GENERATE_MODEL} is not downloaded on this host")
    guard = InferenceGuard(
        targets=[target],
        runtime=runtime,
        access=AccessScope(
            principal_id="live",
            allowed_policies=[InferencePolicy.LOCAL_ONLY],
        ),
    )
    runtime.set_guard(guard)
    binding = RoleBinding(
        role=ModelRole.GENERATOR,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=ModelIdentity(
            model_id=model.model_id,
            exact_tag=model.exact_tag,
            digest=model.digest,
            identity_status=model.identity_status,
            runtime_target_id=target.target_id,
        ),
        location=ExecutionLocation.LOCAL,
        runtime_target_id=target.target_id,
    )
    request = GenerationRequest(
        generation_id="call_live",
        answer_id="answer_live",
        session_id="session_live",
        scope_revision=0,
        inference_revision=0,
        binding_id="binding_live",
        question="Say OK.",
        prompt="Reply with OK.",
        max_tokens=8,
    )
    fragments: list[str] = []
    try:
        async for fragment in runtime.stream(request, binding):
            fragments.append(fragment.text)
    except Exception as error:  # noqa: BLE001 - environment limit, not a code assertion
        message = str(error).lower()
        if "memory" in message or "load" in message or "starting runner" in message:
            pytest.skip(f"runtime could not load {_GENERATE_MODEL}: {error}")
        raise
    assert fragments, "generation returned no fragments"
