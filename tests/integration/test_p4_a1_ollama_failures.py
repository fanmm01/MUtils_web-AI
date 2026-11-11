"""A1 regressions for real Ollama preview and embedding failure categories."""

from __future__ import annotations

import httpx
import pytest

from qa_contracts.errors import ModelChanged, ModelUnavailable, ProviderUnavailable
from qa_contracts.models import (
    AccessScope,
    EmbeddingProfile,
    ExecutionLocation,
    InferencePolicy,
    InstallRequest,
    ModelIdentity,
    ModelRole,
    RoleBinding,
    RuntimeKind,
    RuntimeTarget,
    TransferHandle,
)
from qa_infrastructure.ollama import HttpxOllamaTransport, OllamaInstaller, OllamaRuntime
from qa_infrastructure.providers import ConfiguredEmbedder

_ENDPOINT = "http://127.0.0.1:11436"


def _target() -> RuntimeTarget:
    return RuntimeTarget(target_id="isolated", kind=RuntimeKind.OLLAMA)


def _binding() -> RoleBinding:
    return RoleBinding(
        role=ModelRole.EMBEDDER,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=ModelIdentity(
            model_id="isolated:embed:1",
            exact_tag="embed:1",
            digest="sha256:" + "a" * 64,
            identity_status="resolved",
            runtime_target_id="isolated",
        ),
        location=ExecutionLocation.LOCAL,
        runtime_target_id="isolated",
    )


class Guard:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls = 0

    async def check(self, binding):
        self.calls += 1
        if self.error is not None:
            raise self.error


async def _http_transport(handler) -> HttpxOllamaTransport:
    transport = HttpxOllamaTransport()
    await transport.close()
    transport._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return transport


async def test_generation_memory_failure_has_safe_readable_diagnostic():
    upstream = "model requires more system memory than is available /private/runtime/path"
    transport = await _http_transport(lambda request: httpx.Response(500, json={"error": upstream}))
    try:
        with pytest.raises(ProviderUnavailable, match="model_memory_insufficient") as failure:
            async for _ in transport.stream_json(f"{_ENDPOINT}/api/generate", {"model": "small"}):
                pass
        assert "/private" not in str(failure.value)
    finally:
        await transport.close()


async def test_missing_model_preview_is_unknown_and_never_pulls() -> None:
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(404, json={"error": "model 'embed:1' not found"})

    transport = await _http_transport(respond)
    try:
        installer = OllamaInstaller(
            targets=[_target()], endpoints={"isolated": _ENDPOINT}, transport=transport
        )
        preview = await installer.preview(
            InstallRequest(target_id="isolated", model_ref="embed:1"),
            [_target()],
            AccessScope(principal_id="operator", can_manage_models=True),
        )
        assert preview.identity_status == "unresolved"
        assert preview.expected_identity is None
        assert preview.size_bytes is None and preview.missing_layers is None
        assert {"digest", "size", "missing_layers", "license"} <= set(preview.unknown_fields)
        assert calls == [("POST", "/api/show")]
    finally:
        await transport.close()


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
async def test_preview_propagates_provider_errors(status: int) -> None:
    transport = await _http_transport(lambda request: httpx.Response(status))
    try:
        installer = OllamaInstaller(
            targets=[_target()], endpoints={"isolated": _ENDPOINT}, transport=transport
        )
        with pytest.raises(ProviderUnavailable):
            await installer.preview(
                InstallRequest(target_id="isolated", model_ref="embed:1"),
                [_target()],
                AccessScope(principal_id="operator", can_manage_models=True),
            )
    finally:
        await transport.close()


@pytest.mark.parametrize("source", ["transport", "guard"])
async def test_embedding_isolation_propagates_systemic_failures(source: str) -> None:
    calls = []

    class Transport:
        async def post_json(self, url, body):
            calls.append(body)
            raise ProviderUnavailable("runtime request failed")

    guard = Guard(ProviderUnavailable("catalog unavailable") if source == "guard" else None)
    runtime = OllamaRuntime(
        targets=[_target()], endpoints={"isolated": _ENDPOINT}, transport=Transport(), guard=guard
    )
    with pytest.raises(ProviderUnavailable):
        await runtime.embed_isolating("embed:1", ["good", "also good"], _binding())
    assert len(calls) == (1 if source == "transport" else 0)
    assert guard.calls == 1


async def test_embedding_isolation_keeps_identity_errors() -> None:
    guard = Guard(ModelChanged("old", "new"))
    runtime = OllamaRuntime(targets=[_target()], endpoints={"isolated": _ENDPOINT}, guard=guard)
    try:
        with pytest.raises(ModelChanged):
            await runtime.embed_isolating("embed:1", ["good"], _binding())
    finally:
        await runtime._transport.close()


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), -float("inf")])
async def test_nonfinite_inputs_are_isolated_with_global_offsets(invalid: float) -> None:
    calls = []
    guard = Guard()

    class Transport:
        async def post_json(self, url, body):
            calls.append(dict(body))
            return {
                "embeddings": [
                    [invalid, 0.0] if text == "bad" else [0.5, 0.5] for text in body["input"]
                ]
            }

    runtime = OllamaRuntime(
        targets=[_target()], endpoints={"isolated": _ENDPOINT}, transport=Transport(), guard=guard
    )
    profile = EmbeddingProfile(
        profile_key="test",
        model_id="isolated:embed:1",
        identity=_binding().identity,
        digest=_binding().identity.digest,
        dimension=2,
        normalized=False,
        preprocessing="none",
        truncation_policy="truncate",
        truncation_tokens=32,
    )
    vectors, failed = await ConfiguredEmbedder(runtime=runtime, batch_size=2).embed_partial(
        ["good", "good", "good", "bad", "good"], profile, _binding()
    )
    assert vectors == [[0.5, 0.5]] * 4
    assert failed == [3]
    assert [call["input"] for call in calls] == [
        ["good", "good"],
        ["good", "bad"],
        ["good"],
        ["bad"],
        ["good"],
    ]
    assert all(call["dimensions"] == 2 and call["truncate"] is True for call in calls)
    assert guard.calls == len(calls)


async def test_nan_http_error_is_isolatable_but_generic_500_is_not() -> None:
    import json

    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body["input"])
        if "bad" in body["input"]:
            return httpx.Response(500, json={"error": "json: unsupported value: NaN"})
        return httpx.Response(200, json={"embeddings": [[0.5, 0.5] for _ in body["input"]]})

    transport = await _http_transport(respond)
    try:
        runtime = OllamaRuntime(
            targets=[_target()],
            endpoints={"isolated": _ENDPOINT},
            transport=transport,
            guard=Guard(),
        )
        assert await runtime.embed_isolating("embed:1", ["good", "bad"], _binding()) == [
            [0.5, 0.5],
            None,
        ]
        assert calls == [["good", "bad"], ["good"], ["bad"]]
    finally:
        await transport.close()

    transport = await _http_transport(
        lambda request: httpx.Response(500, json={"error": "runner unavailable"})
    )
    try:
        runtime = OllamaRuntime(
            targets=[_target()],
            endpoints={"isolated": _ENDPOINT},
            transport=transport,
            guard=Guard(),
        )
        with pytest.raises(ProviderUnavailable):
            await runtime.embed_isolating("embed:1", ["good", "bad"], _binding())
    finally:
        await transport.close()


@pytest.mark.parametrize("prefix", ["", "/ollama", "/gateway/ollama/"])
async def test_error_classification_works_behind_an_endpoint_path_prefix(prefix: str) -> None:
    """A prefixed endpoint must still classify "model not found" and NaN.

    Comparing the whole URL path to ``/api/show`` disabled both classifications,
    turning a missing model into a generic 404 and a NaN embedding into a
    generic provider failure.
    """
    import json

    endpoint = f"http://127.0.0.1:11436{prefix.rstrip('/')}"
    calls: list[tuple[str, str]] = []

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/api/show"):
            return httpx.Response(404, json={"error": "model 'embed:1' not found"})
        body = json.loads(request.content)
        if "bad" in body["input"]:
            return httpx.Response(500, json={"error": "json: unsupported value: NaN"})
        return httpx.Response(200, json={"embeddings": [[0.5, 0.5] for _ in body["input"]]})

    transport = await _http_transport(respond)
    try:
        installer = OllamaInstaller(
            targets=[_target()],
            endpoints={"isolated": endpoint},
            transport=transport,
        )
        preview = await installer.preview(
            InstallRequest(target_id="isolated", model_ref="embed:1"),
            [_target()],
            AccessScope(principal_id="operator", can_manage_models=True),
        )
        assert preview.identity_status == "unresolved"

        runtime = OllamaRuntime(
            targets=[_target()],
            endpoints={"isolated": endpoint},
            transport=transport,
            guard=Guard(),
        )
        assert await runtime.embed_isolating("embed:1", ["good", "bad"], _binding()) == [
            [0.5, 0.5],
            None,
        ]
    finally:
        await transport.close()


async def test_a_non_show_404_is_not_reported_as_a_missing_local_model() -> None:
    """Suffix matching must not classify an unrelated operation's 404."""

    def respond(request):
        return httpx.Response(404, json={"error": "model 'embed:1' not found"})

    transport = await _http_transport(respond)
    try:
        runtime = OllamaRuntime(
            targets=[_target()],
            endpoints={"isolated": _ENDPOINT},
            transport=transport,
            guard=Guard(),
        )
        with pytest.raises(ModelUnavailable):
            await runtime.embed("embed:1", ["good"], _binding())
    finally:
        await transport.close()


async def test_pull_error_frame_fails_instead_of_waiting_for_catalog_success() -> None:
    class Transport:
        async def stream_json(self, url, body):
            yield {"error": "pull model manifest: file does not exist"}

    installer = OllamaInstaller(
        targets=[_target()], endpoints={"isolated": _ENDPOINT}, transport=Transport()
    )
    with pytest.raises(ProviderUnavailable):
        async for _ in installer.follow(
            TransferHandle(handle_id="handle", target_id="isolated", model_ref="missing:1")
        ):
            pass
