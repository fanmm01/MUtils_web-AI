"""Live, explicitly-authorized Ollama checks for P4-A1 install and answers.

They are skipped unless ``QA_LIVE_OLLAMA=1`` and only touch a runtime endpoint
chosen by the caller. They never pull without a persisted preview + explicit
confirmation, and they never use the operator's normal model cache: run them
with an isolated ``OLLAMA_MODELS`` service.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

import pytest

from qa_contracts.models import (
    AccessScope,
    ExecutionLocation,
    InferencePolicy,
    InstallRequest,
    ModelIdentity,
    ModelQuery,
    ModelRole,
    RoleBinding,
    RuntimeKind,
    RuntimeTarget,
)
from qa_infrastructure.ollama import HttpxOllamaTransport, OllamaInstaller, OllamaRuntime

_ENABLED = os.environ.get("QA_LIVE_OLLAMA") == "1"
_ENDPOINT = os.environ.get("QA_LIVE_OLLAMA_ENDPOINT", "http://127.0.0.1:11434")
_EMBED = os.environ.get("QA_LIVE_EMBED_MODEL", "all-minilm:latest")
_GENERATE = os.environ.get("QA_LIVE_GENERATE_MODEL", "qwen2.5:0.5b")

pytestmark = [
    pytest.mark.live_ollama,
    pytest.mark.skipif(not _ENABLED, reason="set QA_LIVE_OLLAMA=1 to run live checks"),
]


def _target() -> RuntimeTarget:
    return RuntimeTarget(
        target_id="live",
        kind=RuntimeKind.OLLAMA,
        display_name="live",
        location=ExecutionLocation.LOCAL,
    )


async def _runtime() -> OllamaRuntime:
    return OllamaRuntime(targets=[_target()], endpoints={"live": _ENDPOINT})


async def test_live_absent_model_preview_is_unknown_and_read_only() -> None:
    """A 404 on /api/show is a preview, not an install; nothing may be pulled."""
    transport = HttpxOllamaTransport()
    calls: list[str] = []

    class _Recording:
        async def get(self, url: str) -> Mapping[str, Any]:
            calls.append(f"GET {url}")
            return await transport.get(url)

        async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
            calls.append(f"POST {url}")
            return await transport.post_json(url, body)

        def stream_json(self, url: str, body: Mapping[str, Any]):
            calls.append(f"STREAM {url}")
            return transport.stream_json(url, body)

    try:
        installer = OllamaInstaller(
            targets=[_target()], endpoints={"live": _ENDPOINT}, transport=_Recording()
        )
        model = os.environ.get("QA_LIVE_ABSENT_MODEL", "this-model-does-not-exist:latest")
        preview = await installer.preview(
            InstallRequest(target_id="live", model_ref=model),
            [_target()],
            AccessScope(principal_id="live", can_manage_models=True),
        )
        assert preview.identity_status == "unresolved"
        assert preview.expected_identity is None
        assert preview.size_bytes is None and preview.missing_layers is None
        assert {"digest", "size", "missing_layers", "license"} <= set(preview.unknown_fields)
        assert not any(
            call.startswith(("STREAM ", "POST ")) and "/api/pull" in call for call in calls
        )
    finally:
        await transport.close()


async def test_live_embedding_batch_isolates_only_nonfinite_inputs() -> None:
    runtime = await _runtime()
    try:
        models = await runtime.list_models(_target(), ModelQuery(limit=50))
        model = next((item for item in models if item.exact_tag == _EMBED), None)
        if model is None:
            pytest.skip(f"{_EMBED} is not installed in the selected cache")
        guard_binding = RoleBinding(
            role=ModelRole.EMBEDDER,
            policy=InferencePolicy.LOCAL_ONLY,
            identity=ModelIdentity(
                model_id=model.model_id,
                exact_tag=model.exact_tag,
                digest=model.digest,
                identity_status=model.identity_status,
                runtime_target_id="live",
            ),
            location=ExecutionLocation.LOCAL,
            runtime_target_id="live",
        )
        from qa_infrastructure.ollama import InferenceGuard

        runtime.set_guard(
            InferenceGuard(
                targets=[_target()],
                runtime=runtime,
                access=AccessScope(
                    principal_id="live", allowed_policies=[InferencePolicy.LOCAL_ONLY]
                ),
            )
        )
        vectors = await runtime.embed_isolating(
            model.exact_tag, ["安装步骤", "重启电脑"], guard_binding, dimensions=8
        )
        assert vectors[0] is not None and len(vectors[0]) == 8
        assert vectors[1] is not None and len(vectors[1]) == 8
    finally:
        await runtime._transport.close()
