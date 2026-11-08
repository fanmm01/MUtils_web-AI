"""Recorded HTTP tests for the A1 Ollama adapter; no live runtime is used."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from typing import Any

import pytest

from qa_contracts.answers import GenerationRequest
from qa_contracts.errors import (
    InferencePolicyViolation,
    ModelChanged,
    PermissionDenied,
    ValidationFailed,
)
from qa_contracts.models import (
    AccessScope,
    ExecutionLocation,
    InferencePolicy,
    ModelIdentity,
    ModelRef,
    ModelRole,
    RoleBinding,
    RuntimeKind,
    RuntimeTarget,
)
from qa_infrastructure.ollama import (
    InferenceGuard,
    OllamaDiscovery,
    OllamaInstaller,
    OllamaRuntime,
)

_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64


class RecordingTransport:
    def __init__(self) -> None:
        self.get_responses: dict[str, Mapping[str, Any]] = {}
        self.post_responses: dict[str, Mapping[str, Any]] = {}
        self.get_calls: list[str] = []
        self.post_calls: list[tuple[str, dict[str, Any]]] = []
        self.stream_calls: list[tuple[str, dict[str, Any]]] = []
        self.stream_responses: dict[str, list[Mapping[str, Any]]] = {}

    async def get(self, url: str) -> Mapping[str, Any]:
        self.get_calls.append(url)
        if url not in self.get_responses:
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("unrecorded fake request")
        return self.get_responses[url]

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.post_calls.append((url, dict(body)))
        if url not in self.post_responses:
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("unrecorded fake request")
        return self.post_responses[url]

    async def _stream(self, url: str, body: Mapping[str, Any]):
        self.stream_calls.append((url, dict(body)))
        if url not in self.stream_responses:
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("unrecorded fake request")
        for item in self.stream_responses[url]:
            yield item

    def stream_json(self, url: str, body: Mapping[str, Any]) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


class CountingGuard:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls = 0
        self.error = error

    async def check(self, binding: RoleBinding) -> None:
        self.calls += 1
        if self.error:
            raise self.error


def _target(target_id: str = "ollama") -> RuntimeTarget:
    return RuntimeTarget(target_id=target_id, kind=RuntimeKind.OLLAMA)


def _identity(digest: str = _DIGEST_A, tag: str = "qwen3:8b") -> ModelIdentity:
    return ModelIdentity(
        model_id="ollama:qwen3:8b",
        exact_tag=tag,
        digest=digest,
        identity_status="resolved",
        runtime_target_id="ollama",
    )


def _binding(
    role: ModelRole = ModelRole.GENERATOR,
    digest: str = _DIGEST_A,
    tag: str = "qwen3:8b",
) -> RoleBinding:
    return RoleBinding(
        role=role,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=_identity(digest, tag),
        location=ExecutionLocation.LOCAL,
        runtime_target_id="ollama",
    )


def _runtime(
    transport: RecordingTransport,
    guard: CountingGuard | None = None,
    *,
    targets: list[RuntimeTarget] | None = None,
    endpoints: dict[str, str] | None = None,
) -> OllamaRuntime:
    return OllamaRuntime(
        targets=targets or [_target()],
        endpoints=endpoints or {"ollama": "http://127.0.0.1:11434"},
        transport=transport,
        guard=guard,
    )


@pytest.mark.asyncio
async def test_construction_is_side_effect_free_and_rejects_unallowlisted_endpoints() -> None:
    transport = RecordingTransport()
    _runtime(transport)
    assert transport.get_calls == []
    assert transport.post_calls == []
    with pytest.raises(ValueError, match="outside the server allow-list"):
        _runtime(transport, endpoints={"arbitrary": "http://127.0.0.1:11434"})
    with pytest.raises(ValueError, match="loopback"):
        _runtime(
            transport,
            endpoints={"ollama": "http://192.0.2.1:11434"},
        )


@pytest.mark.asyncio
async def test_discovery_checks_management_and_target_allowlist_before_http() -> None:
    transport = RecordingTransport()
    runtime = _runtime(transport)
    discovery = OllamaDiscovery(
        targets=[_target()],
        endpoints={"ollama": "http://127.0.0.1:11434"},
        runtime=runtime,
    )
    with pytest.raises(PermissionDenied):
        await discovery.discover(
            __import__("qa_contracts.models", fromlist=["DiscoveryRequest"]).DiscoveryRequest(
                target_ids=["ollama"]
            ),
            access=AccessScope(principal_id="viewer"),
        )
    with pytest.raises(ValidationFailed):
        await discovery.discover(
            __import__("qa_contracts.models", fromlist=["DiscoveryRequest"]).DiscoveryRequest(
                target_ids=["outside"]
            ),
            access=AccessScope(principal_id="admin", can_manage_models=True),
        )
    assert transport.get_calls == []

    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    report = await discovery.discover(
        __import__("qa_contracts.models", fromlist=["DiscoveryRequest"]).DiscoveryRequest(
            target_ids=["ollama"]
        ),
        access=AccessScope(principal_id="admin", can_manage_models=True),
    )
    assert report.runtimes[0].version == "0.17.5"
    assert transport.get_calls == ["http://127.0.0.1:11434/api/version"]


@pytest.mark.asyncio
async def test_tags_preserve_unknown_digest_and_resolve_complete_digest() -> None:
    transport = RecordingTransport()
    runtime = _runtime(transport)
    url = "http://127.0.0.1:11434/api/tags"
    transport.get_responses[url] = {
        "models": [
            {"name": "qwen3:8b", "size": 1234, "digest": "not-a-digest"},
            {"name": "bge-m3:latest", "size": 5678, "digest": _DIGEST_A},
        ]
    }
    models = await runtime.list_models(
        _target(), __import__("qa_contracts.models", fromlist=["ModelQuery"]).ModelQuery()
    )
    assert [item.exact_tag for item in models] == ["qwen3:8b", "bge-m3:latest"]
    assert models[0].identity_status == "unresolved" and models[0].digest is None
    assert models[1].identity_status == "resolved" and models[1].digest == _DIGEST_A
    assert models[0].installed.value == "present"
    assert models[0].downloaded.value == "present"


@pytest.mark.asyncio
async def test_inspect_fails_closed_on_digest_drift_or_unresolved_identity() -> None:
    transport = RecordingTransport()
    runtime = _runtime(transport)
    url = "http://127.0.0.1:11434/api/tags"
    transport.get_responses[url] = {"models": [{"name": "qwen3:8b", "digest": _DIGEST_B}]}
    pinned = ModelRef(
        model_id="ollama:qwen3:8b",
        runtime_target_id="ollama",
        exact_tag="qwen3:8b",
        identity_status="resolved",
        digest=_DIGEST_A,
    )
    with pytest.raises(ModelChanged):
        await runtime.inspect(pinned)
    unresolved = ModelRef(
        model_id="ollama:qwen3:8b",
        runtime_target_id="ollama",
        exact_tag="qwen3:8b",
        identity_status="unresolved",
        digest=None,
    )
    observed = await runtime.inspect(unresolved)
    assert observed.digest == _DIGEST_B and observed.identity_status == "resolved"

    transport.get_responses[url] = {"models": [{"name": "qwen3:8b", "digest": "tag"}]}
    unresolved_result = await runtime.inspect(unresolved)
    assert unresolved_result.identity_status == "unresolved"
    assert unresolved_result.digest is None


@pytest.mark.asyncio
async def test_identity_and_policy_guard_run_before_every_provider_request() -> None:
    transport = RecordingTransport()
    failing_guard = CountingGuard(InferencePolicyViolation("generator"))
    runtime = _runtime(transport, failing_guard)
    request = GenerationRequest(
        generation_id="call1",
        answer_id="answer1",
        session_id="session1",
        scope_revision=0,
        inference_revision=0,
        binding_id="binding1",
        question="question",
        prompt="prompt",
        max_tokens=20,
    )
    with pytest.raises(InferencePolicyViolation):
        async for _ in runtime.stream(request, _binding()):
            pass
    assert failing_guard.calls == 1
    assert transport.stream_calls == []

    # Before an actual provider request the guard inspects the current digest.
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_B}]
    }
    strict_guard = InferenceGuard(targets=[_target()], runtime=runtime)
    runtime._guard = strict_guard
    with pytest.raises(ModelChanged):
        async for _ in runtime.stream(request, _binding()):
            pass
    assert transport.stream_calls == []


@pytest.mark.asyncio
async def test_embed_calls_guard_before_network_and_validates_shape() -> None:
    transport = RecordingTransport()
    guard = CountingGuard(InferencePolicyViolation("embedder"))
    runtime = _runtime(transport, guard)
    with pytest.raises(InferencePolicyViolation):
        await runtime.embed(
            "bge-m3:latest",
            ["text"],
            _binding(ModelRole.EMBEDDER, tag="bge-m3:latest"),
        )
    assert guard.calls == 1
    assert transport.post_calls == []

    guard.error = None
    url = "http://127.0.0.1:11434/api/embed"
    transport.post_responses[url] = {"embeddings": [[0.1, 0.2]]}
    vectors = await runtime.embed(
        "bge-m3:latest",
        ["text"],
        _binding(ModelRole.EMBEDDER, tag="bge-m3:latest"),
        dimensions=2,
    )
    assert vectors == [[0.1, 0.2]]
    assert guard.calls == 2
    assert transport.post_calls[0][1]["input"] == ["text"]


@pytest.mark.asyncio
async def test_generator_stream_is_recorded_and_unknown_cancel_is_not_claimed() -> None:
    transport = RecordingTransport()
    runtime = _runtime(transport, CountingGuard())
    url = "http://127.0.0.1:11434/api/generate"
    transport.stream_responses[url] = [
        {"response": "answer", "done": False},
        {"response": "!", "done": True},
    ]
    request = GenerationRequest(
        generation_id="call1",
        answer_id="answer1",
        session_id="session1",
        scope_revision=0,
        inference_revision=0,
        binding_id="binding1",
        question="question",
        prompt="prompt",
        max_tokens=20,
    )
    fragments = [fragment async for fragment in runtime.stream(request, _binding())]
    assert [item.text for item in fragments] == ["answer", "!"]
    assert transport.stream_calls[0][1]["stream"] is True
    result = await runtime.cancel_call(
        __import__("qa_contracts.models", fromlist=["TransferHandle"]).TransferHandle(
            handle_id="transfer1", target_id="ollama", model_ref="qwen3:8b"
        )
    )
    assert result.state == "outcome_unknown"


def test_installer_preview_is_read_only_and_marks_unknown_metadata() -> None:
    transport = RecordingTransport()
    transport.post_responses["http://127.0.0.1:11434/api/show"] = {
        "details": {"family": "llama"},
        "license": "MIT",
    }
    installer = OllamaInstaller(
        targets=[_target()],
        endpoints={"ollama": "http://127.0.0.1:11434"},
        transport=transport,
    )
    preview = asyncio.run(
        installer.preview(
            __import__("qa_contracts.models", fromlist=["InstallRequest"]).InstallRequest(
                target_id="ollama", model_ref="qwen3:8b"
            ),
            [_target()],
            AccessScope(principal_id="admin", can_manage_models=True),
        )
    )
    assert preview.identity_status == "unresolved"
    assert preview.expected_identity is None
    assert "digest" in preview.unknown_fields
    assert transport.post_calls == [
        ("http://127.0.0.1:11434/api/show", {"name": "qwen3:8b"})
    ]
    assert transport.stream_calls == []


@pytest.mark.asyncio
async def test_guard_allow_list_rejects_a_policy_the_server_never_granted() -> None:
    """The server-configured guard must fail closed without a DTO in front."""
    transport = RecordingTransport()
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    runtime = _runtime(transport, CountingGuard())
    guard = InferenceGuard(
        targets=[_target()],
        runtime=runtime,
        access=AccessScope(
            principal_id="server",
            allowed_policies=[InferencePolicy.LOCAL_ONLY],
        ),
    )
    runtime._guard = guard
    binding = _binding().model_copy(update={"policy": InferencePolicy.CONFIGURED})
    with pytest.raises(InferencePolicyViolation):
        async for _ in runtime.stream(
            GenerationRequest(
                generation_id="call1",
                answer_id="answer1",
                session_id="session1",
                scope_revision=0,
                inference_revision=0,
                binding_id="binding1",
                question="q",
                prompt="p",
            ),
            binding,
        ):
            pass
    assert transport.stream_calls == []


async def test_embed_batch_isolation_names_the_unembeddable_input() -> None:
    """One NaN-producing input must not fail every other chunk in the batch."""
    from qa_contracts.errors import ProviderUnavailable

    class _Transport:
        """Only ``post_json`` is exercised; the whole batch fails when one text does."""

        async def post_json(self, url, body):  # type: ignore[no-untyped-def]
            inputs = body["input"]
            if any("bad" in text for text in inputs):
                raise ProviderUnavailable("runtime returned HTTP 500")
            return {"embeddings": [[0.5, 0.5] for _ in inputs]}

    runtime = _runtime(_Transport(), CountingGuard())  # type: ignore[arg-type]
    binding = _binding(role=ModelRole.EMBEDDER)
    result = await runtime.embed_isolating(
        "qwen3:8b", ["good", "bad", "also good"], binding
    )
    assert result[0] == [0.5, 0.5]
    assert result[1] is None
    assert result[2] == [0.5, 0.5]


async def test_support_check_ignores_line_break_whitespace_but_not_paraphrase() -> None:
    """A copied sentence split across a PDF line break must still verify."""
    from qa_contracts.knowledge import Chunk, Locator, LocatorKind
    from qa_infrastructure.providers import ConfiguredSupportChecker

    checker = ConfiguredSupportChecker(runtime=None)
    chunk = Chunk(
        chunk_id="c1",
        kb_id="kb1",
        version_id="v1",
        revision_id="r1",
        content_hash="h1",
        text="普通检定需要掷 roll 结果\n于或小于技能值的点数",
        locator=Locator(kind=LocatorKind.PDF_PAGE, page=7),
        ordinal=0,
    )
    binding = _binding(role=ModelRole.SUPPORT_CHECKER)
    copied = "普通检定需要掷 roll 结果于或小于技能值的点数"
    assert await checker.check(copied, [chunk], binding) is True
    paraphrased = "普通检定要掷骰，结果不超过技能值即可"
    assert await checker.check(paraphrased, [chunk], binding) is False
