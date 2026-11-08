"""A1 Ollama adapter guard edges: every refusal path must be reachable and explicit."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx
import pytest

from qa_contracts.answers import GenerationRequest
from qa_contracts.errors import (
    InferencePolicyViolation,
    ModelCapabilityMissing,
    ModelChanged,
    ModelUnavailable,
    PermissionDenied,
    ProviderUnavailable,
    ValidationFailed,
)
from qa_contracts.models import (
    AccessScope,
    DiscoveryRequest,
    ExecutionLocation,
    InferencePolicy,
    InstallConfirmation,
    InstallPlan,
    InstallPreview,
    ModelIdentity,
    ModelQuery,
    ModelRef,
    ModelRole,
    RoleBinding,
    RuntimeKind,
    RuntimeTarget,
    TransferHandle,
)
from qa_infrastructure.ollama import (
    HttpxOllamaTransport,
    InferenceGuard,
    OllamaDiscovery,
    OllamaInstaller,
    OllamaRuntime,
    _float_vector,
    _validate_endpoints,
)

_DIGEST = "sha256:" + "a" * 64
_ENDPOINT = "http://127.0.0.1:11434"


class Transport:
    def __init__(self) -> None:
        self.get_calls: list[str] = []
        self.post_calls: list[tuple[str, dict[str, Any]]] = []
        self.stream_calls: list[tuple[str, dict[str, Any]]] = []
        self.get_responses: dict[str, Any] = {}
        self.post_responses: dict[str, Any] = {}
        self.stream_response: list[Mapping[str, Any]] = []

    async def get(self, url: str) -> Mapping[str, Any]:
        self.get_calls.append(url)
        response = self.get_responses[url]
        if isinstance(response, Exception):
            raise response
        return response

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.post_calls.append((url, dict(body)))
        response = self.post_responses[url]
        if isinstance(response, Exception):
            raise response
        return response

    async def stream_json(self, url: str, body: Mapping[str, Any]):
        self.stream_calls.append((url, dict(body)))
        for item in self.stream_response:
            yield item


class Guard:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls = 0

    async def check(self, binding: RoleBinding) -> None:
        self.calls += 1
        if self.error is not None:
            raise self.error


def _target(target_id: str = "t") -> RuntimeTarget:
    return RuntimeTarget(target_id=target_id, kind=RuntimeKind.OLLAMA)


def _identity() -> ModelIdentity:
    return ModelIdentity(
        model_id="t:m",
        exact_tag="m:1",
        digest=_DIGEST,
        identity_status="resolved",
        runtime_target_id="t",
    )


def _binding(role: ModelRole = ModelRole.GENERATOR, target: str = "t") -> RoleBinding:
    return RoleBinding(
        role=role,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=_identity(),
        location=ExecutionLocation.LOCAL,
        runtime_target_id=target,
    )


def _runtime(transport: Transport, guard: Guard | None = None) -> OllamaRuntime:
    return OllamaRuntime(
        targets=[_target()], endpoints={"t": _ENDPOINT}, transport=transport, guard=guard
    )


def _request() -> GenerationRequest:
    return GenerationRequest(
        generation_id="g",
        answer_id="a",
        session_id="s",
        scope_revision=0,
        inference_revision=0,
        binding_id="b",
        question="q",
        prompt="p",
    )


async def test_endpoint_and_target_validation_edges() -> None:
    with pytest.raises(ValueError, match="unique"):
        _validate_endpoints([_target(), _target()], {})
    with pytest.raises(ValueError, match="outside the server allow-list"):
        _validate_endpoints([_target()], {"other": _ENDPOINT})
    # A local target pointing at a remote URL is rejected before any request.
    remote = RuntimeTarget(
        target_id="t", kind=RuntimeKind.OLLAMA, location=ExecutionLocation.LOCAL
    )
    with pytest.raises(ValueError, match="loopback"):
        _validate_endpoints([remote], {"t": "http://example.com:11434"})
    with pytest.raises(ValueError, match="absolute HTTP URL"):
        _validate_endpoints([_target()], {"t": "ftp://127.0.0.1:1"})
    with pytest.raises(ValueError, match="credentials"):
        _validate_endpoints([_target()], {"t": "http://user:pass@127.0.0.1:11434"})
    runtime = _runtime(Transport())
    with pytest.raises(ValidationFailed):
        await runtime.probe(_target("other"))


async def test_guard_rejects_unknown_targets_policy_and_missing_slot() -> None:
    transport = Transport()
    transport.get_responses[f"{_ENDPOINT}/api/tags"] = {
        "models": [{"name": "m:1", "digest": _DIGEST}]
    }
    runtime = _runtime(transport)
    guard = InferenceGuard(
        targets=[_target()],
        runtime=runtime,
        access=AccessScope(
            principal_id="p", allowed_policies=[InferencePolicy.LOCAL_ONLY]
        ),
    )
    with pytest.raises(InferencePolicyViolation):
        await guard.check(
            _binding().model_copy(update={"policy": InferencePolicy.CONFIGURED})
        )
    # The guard's allow-list is independent of what the runtime can reach.
    empty_guard = InferenceGuard(targets=[], runtime=runtime)
    with pytest.raises(ModelCapabilityMissing):
        await empty_guard.check(_binding())
    # With no guard wired, the runtime fails closed before any provider call.
    runtime._guard = None
    with pytest.raises(InferencePolicyViolation):
        await runtime._check(_binding(), ModelRole.GENERATOR)
    with pytest.raises(InferencePolicyViolation):
        await runtime.embed("m:1", ["x"], _binding(ModelRole.EMBEDDER))


async def test_runtime_requires_a_guard_and_valid_target_before_requests() -> None:
    transport = Transport()
    runtime = _runtime(transport)
    with pytest.raises(InferencePolicyViolation):
        await runtime.embed("m:1", ["x"], _binding(ModelRole.EMBEDDER))
    with pytest.raises(ModelCapabilityMissing):
        await runtime._check(_binding(ModelRole.GENERATOR), ModelRole.EMBEDDER)
    runtime._guard = Guard()
    with pytest.raises(ValidationFailed):
        await runtime.probe(_target("other"))
    with pytest.raises(ValidationFailed):
        runtime._endpoint("missing")
    with pytest.raises(ValidationFailed):
        runtime._target("missing")


async def test_probe_and_discovery_permission_and_shape_edges() -> None:
    transport = Transport()
    runtime = _runtime(transport)
    transport.get_responses[f"{_ENDPOINT}/api/version"] = {"version": "1"}
    transport.get_responses[f"{_ENDPOINT}/api/tags"] = {"models": []}
    discovery = OllamaDiscovery(
        targets=[_target()], endpoints={"t": _ENDPOINT}, runtime=runtime
    )
    with pytest.raises(PermissionDenied):
        await discovery.discover(
            DiscoveryRequest(target_ids=["t"]),
            [_target()],
            AccessScope(principal_id="p"),
        )
    # probe on an unreachable runtime is a valid observation, not an error
    transport.get_responses[f"{_ENDPOINT}/api/version"] = ProviderUnavailable("down")
    status = await runtime.probe(_target())
    assert status.running == "absent"


async def test_list_models_and_inspect_reject_invalid_shapes() -> None:
    transport = Transport()
    runtime = _runtime(transport)
    url = f"{_ENDPOINT}/api/tags"
    transport.get_responses[url] = {"models": "not-a-list"}
    with pytest.raises(ProviderUnavailable):
        await runtime.list_models(_target(), ModelQuery())
    transport.get_responses[url] = {"models": [1]}
    with pytest.raises(ProviderUnavailable):
        await runtime.list_models(_target(), ModelQuery())
    transport.get_responses[url] = {"models": [{"name": None}, {"name": "m:1"}]}
    models = await runtime.list_models(_target(), ModelQuery())
    assert [model.exact_tag for model in models] == ["m:1"]
    transport.get_responses[url] = {"models": "bad"}
    with pytest.raises(ProviderUnavailable):
        await runtime.inspect(
            ModelRef(model_id="t:m", runtime_target_id="t", exact_tag="m:1")
        )
    transport.get_responses[url] = {"models": []}
    with pytest.raises(ModelUnavailable):
        await runtime.inspect(
            ModelRef(model_id="t:m", runtime_target_id="t", exact_tag="m:1")
        )
    transport.get_responses[url] = {"models": [{"name": "m:1", "digest": _DIGEST}]}
    assert await runtime.list_models(_target(), ModelQuery(runtime_target_id="other")) == []


async def test_embed_rejects_wrong_model_and_invalid_vectors() -> None:
    transport = Transport()
    runtime = _runtime(transport, Guard())
    binding = _binding(ModelRole.EMBEDDER)
    assert await runtime.embed("m:1", [], binding) == []
    with pytest.raises(ModelChanged):
        await runtime.embed("other:1", ["x"], binding)
    url = f"{_ENDPOINT}/api/embed"
    transport.post_responses[url] = {"embeddings": [[0.1]]}
    with pytest.raises(ProviderUnavailable):
        await runtime.embed("m:1", ["a", "b"], binding)
    transport.post_responses[url] = {"embeddings": [[0.1, 0.2], [0.3]]}
    with pytest.raises(ProviderUnavailable):
        await runtime.embed("m:1", ["a", "b"], binding)
    transport.post_responses[url] = {"embeddings": [[0.1, 0.2]]}
    with pytest.raises(ProviderUnavailable, match="dimension"):
        await runtime.embed("m:1", ["a"], binding, dimensions=4)
    with pytest.raises(ProviderUnavailable):
        _float_vector([1, "x"])
    with pytest.raises(ProviderUnavailable):
        _float_vector([])


async def test_stream_rejects_bad_requests_and_provider_errors() -> None:
    transport = Transport()
    runtime = _runtime(transport, Guard())
    with pytest.raises(ValidationFailed):
        async for _ in runtime.stream(_request().model_copy(update={"binding_id": ""}), _binding()):
            pass
    with pytest.raises(ValidationFailed):
        async for _ in runtime.stream(_request().model_copy(update={"prompt": ""}), _binding()):
            pass
    transport.stream_response = [{"error": "boom"}]
    with pytest.raises(ProviderUnavailable):
        async for _ in runtime.stream(_request(), _binding()):
            pass
    transport.stream_response = [{"response": "", "done": True}]
    fragments = [item async for item in runtime.stream(_request(), _binding())]
    assert fragments == []


async def test_installer_guards_and_handles() -> None:
    transport = Transport()
    installer = OllamaInstaller(
        targets=[_target()], endpoints={"t": _ENDPOINT}, transport=transport
    )
    preview = InstallPreview(
        preview_id="p",
        target_id="t",
        target_location=ExecutionLocation.LOCAL,
        model_ref="m:1",
        preview_hash="h",
        principal_id="p",
        expires_at="2999-01-01T00:00:00Z",
    )
    with pytest.raises(ValidationFailed):
        await installer.start(
            InstallPlan(preview_id="p", target_id="t", model_ref="other"),
            preview,
            InstallConfirmation(preview_id="p", preview_hash="h", confirmed=True),
            AccessScope(principal_id="p", can_manage_models=True),
            "",
            "",
        )
    with pytest.raises(ModelCapabilityMissing):
        await installer.start(
            InstallPlan(preview_id="p", target_id="missing", model_ref="m:1"),
            preview.model_copy(update={"target_id": "missing"}),
            InstallConfirmation(preview_id="p", preview_hash="h", confirmed=True),
            AccessScope(principal_id="p", can_manage_models=True),
            "",
            "",
        )
    with pytest.raises(ModelCapabilityMissing):
        await installer.resume(
            InstallPlan(preview_id="p", target_id="missing", model_ref="m:1"),
            None,
        )
    assert await installer.cancel(
        TransferHandle(handle_id="h", target_id="t", model_ref="m:1")
    )


async def test_installer_reconcile_unknown_edges() -> None:
    transport = Transport()
    installer = OllamaInstaller(
        targets=[_target()], endpoints={"t": _ENDPOINT}, transport=transport
    )
    handle = TransferHandle(handle_id="h", target_id="t", model_ref="m:1")
    assert (await installer.reconcile(
        InstallPlan(preview_id="p", target_id="t", model_ref="m:1"), None
    )).outcome_unknown is True
    runtime = _runtime(transport)
    installer = OllamaInstaller(
        targets=[_target()], endpoints={"t": _ENDPOINT}, transport=transport, runtime=runtime
    )
    plan = InstallPlan(preview_id="p", target_id="t", model_ref="m:1")
    transport.get_responses[f"{_ENDPOINT}/api/tags"] = ProviderUnavailable("down")
    assert (await installer.reconcile(plan, handle)).outcome_unknown is True
    transport.get_responses[f"{_ENDPOINT}/api/tags"] = {"models": []}
    assert (await installer.reconcile(plan, handle)).outcome_unknown is True
    transport.get_responses[f"{_ENDPOINT}/api/tags"] = {
        "models": [{"name": "m:1", "digest": _DIGEST, "size": 5}]
    }
    state = await installer.reconcile(plan, handle)
    assert state.phase == "completed" and state.bytes_downloaded == 5


async def test_http_transport_maps_errors_and_invalid_json() -> None:
    transport = HttpxOllamaTransport()
    await transport.close()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/bad":
            return httpx.Response(200, content=b"not-json")
        if request.url.path == "/list":
            return httpx.Response(200, json=[1])
        if request.url.path == "/stream":
            return httpx.Response(200, content=b"not-json\n")
        return httpx.Response(404)

    transport._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ProviderUnavailable, match="invalid JSON"):
            await transport.get("http://x/bad")
        with pytest.raises(ProviderUnavailable, match="invalid response"):
            await transport.get("http://x/list")
        with pytest.raises(ModelUnavailable):
            await transport.get("http://x/missing")
        stream = transport.stream_json("http://x/stream", {})
        with pytest.raises(ProviderUnavailable, match="streaming JSON"):
            async for _ in stream:
                pass
    finally:
        await transport.close()

    class Broken:
        async def get(self, url):
            raise httpx.ConnectError("boom")

    transport._client = httpx.AsyncClient(transport=httpx.MockTransport(Broken))
    del Broken
