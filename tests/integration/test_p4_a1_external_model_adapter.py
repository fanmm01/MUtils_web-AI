"""G1: the external (OpenAI-compatible) adapter is structural and honest.

No live endpoint, credential or paid call is used. The transport is a local
``httpx.MockTransport`` so the request shape and guards are testable, while a
deployment without an endpoint/credential is reported as blocked instead of
being assumed to work.
"""

from __future__ import annotations

import json

import httpx
import pytest

from qa_contracts.answers import GenerationRequest
from qa_contracts.errors import (
    InferencePolicyViolation,
    ProviderUnavailable,
)
from qa_contracts.models import (
    ExecutionLocation,
    InferencePolicy,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_infrastructure.openai_compatible import (
    OpenAICompatibleRuntime,
    build_external_runtime,
)

_ENDPOINT = "https://models.example.invalid"


def _binding(
    *,
    role: ModelRole = ModelRole.GENERATOR,
    policy: InferencePolicy = InferencePolicy.CONFIGURED,
    location: ExecutionLocation = ExecutionLocation.CONFIGURED_REMOTE,
) -> RoleBinding:
    return RoleBinding(
        role=role,
        policy=policy,
        identity=ModelIdentity(
            model_id="remote:gpt-test",
            exact_tag="gpt-test",
            digest="sha256:" + "a" * 64,
            identity_status="resolved",
            runtime_target_id="remote",
        ),
        location=location,
        runtime_target_id="remote",
    )


def _request() -> GenerationRequest:
    return GenerationRequest(
        generation_id="g1",
        answer_id="a1",
        session_id="s1",
        scope_revision=0,
        inference_revision=0,
        binding_id="b1",
        question="q",
        prompt="请回答",
        max_tokens=16,
    )


def test_no_configured_endpoint_is_a_blocked_state_not_a_fake_provider() -> None:
    assert build_external_runtime(endpoint=None) is None
    assert build_external_runtime(endpoint="   ") is None


def test_building_an_adapter_makes_no_network_call(monkeypatch) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(500)

    runtime = build_external_runtime(endpoint=_ENDPOINT)
    assert runtime is not None
    assert calls == []
    runtime._transport = httpx.MockTransport(handler)  # type: ignore[attr-defined]
    del runtime


@pytest.mark.asyncio
async def test_a_local_only_binding_never_reaches_the_external_endpoint(
    monkeypatch,
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"data": []})

    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "test-key")
    runtime = OpenAICompatibleRuntime(
        endpoint=_ENDPOINT, transport=httpx.MockTransport(handler)
    )
    try:
        with pytest.raises(InferencePolicyViolation):
            async for _ in runtime.stream(
                _request(), _binding(policy=InferencePolicy.LOCAL_ONLY)
            ):
                pass
        with pytest.raises(InferencePolicyViolation):
            await runtime.embed(
                "gpt-test",
                ["x"],
                _binding(
                    role=ModelRole.EMBEDDER, policy=InferencePolicy.LOCAL_ONLY
                ),
            )
        assert calls == []
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_a_local_location_binding_is_refused() -> None:
    runtime = OpenAICompatibleRuntime(
        endpoint=_ENDPOINT,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
    )
    try:
        with pytest.raises(InferencePolicyViolation):
            async for _ in runtime.stream(
                _request(),
                _binding(
                    policy=InferencePolicy.CONFIGURED,
                    location=ExecutionLocation.LOCAL,
                ),
            ):
                pass
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_a_missing_credential_is_reported_without_calling_out(
    monkeypatch,
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"data": []})

    monkeypatch.delenv("QA_EXTERNAL_MODEL_API_KEY", raising=False)
    runtime = OpenAICompatibleRuntime(
        endpoint=_ENDPOINT, transport=httpx.MockTransport(handler)
    )
    try:
        with pytest.raises(ProviderUnavailable, match="QA_EXTERNAL_MODEL_API_KEY"):
            await runtime.list_models()
        assert calls == []
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_a_configured_adapter_streams_chat_completion_fragments(
    monkeypatch,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content)
        assert body["model"] == "gpt-test"
        assert body["stream"] is True
        lines = [
            'data: {"choices": [{"delta": {"content": "你好"}}]}',
            'data: {"choices": [{"delta": {"content": "，世界"}}]}',
            "data: [DONE]",
        ]
        return httpx.Response(200, text="\n\n".join(lines) + "\n\n")

    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "test-key")
    runtime = OpenAICompatibleRuntime(
        endpoint=_ENDPOINT, transport=httpx.MockTransport(handler)
    )
    try:
        fragments = [
            fragment.text
            async for fragment in runtime.stream(_request(), _binding())
        ]
        assert fragments == ["你好", "，世界"]
        assert seen and seen[0].headers["authorization"] == "Bearer test-key"
        # The credential is never part of the URL or body.
        assert "test-key" not in str(seen[0].url)
        assert "test-key" not in seen[0].content.decode("utf-8")
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_a_rejected_credential_is_not_retried_as_success(monkeypatch) -> None:
    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "bad")
    runtime = OpenAICompatibleRuntime(
        endpoint=_ENDPOINT,
        transport=httpx.MockTransport(lambda request: httpx.Response(401)),
    )
    try:
        with pytest.raises(ProviderUnavailable, match="credential"):
            await runtime.list_models()
    finally:
        await runtime.close()


def test_the_external_adapter_is_reachable_from_the_provider_bundle(monkeypatch) -> None:
    """G1 接线证据: a configured_remote binding reaches the external adapter.

    ``build_provider`` is the production assembly point; with an external
    endpoint configured it must install an adapter the generator actually
    routes to. No network happens here.
    """
    from qa_infrastructure.providers import build_provider

    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, text='data: {"choices": [{"delta": {"content": "hi"}}]}\n\n')

    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "test-key")
    external = OpenAICompatibleRuntime(
        endpoint=_ENDPOINT, transport=httpx.MockTransport(handler)
    )
    bundle = build_provider(None, external=external)
    assert bundle.generator is not None

    async def collect() -> list[str]:
        return [
            fragment.text
            async for fragment in bundle.generator.stream(_request(), _binding())
        ]

    import asyncio

    assert asyncio.run(collect()) == ["hi"]
    assert calls


def test_a_remote_binding_without_a_configured_endpoint_fails_explicitly() -> None:
    """No external endpoint is a BLOCKED state, never a local fallback."""
    from qa_infrastructure.providers import build_provider

    bundle = build_provider(None)
    assert bundle.generator is None


def test_a_configured_remote_binding_never_falls_back_to_the_local_runtime() -> None:
    """A failing remote call must surface, not silently use the local runtime."""
    import asyncio

    from qa_infrastructure.providers import ConfiguredGenerator

    class LocalRuntime:
        def __init__(self) -> None:
            self.called = False

        def stream(self, request, binding):  # noqa: ANN001, ANN202
            self.called = True
            raise AssertionError("a remote binding must not use the local runtime")

    class FailingExternal:
        def stream(self, request, binding):  # noqa: ANN001, ANN202
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("external model is unreachable")

    local = LocalRuntime()
    generator = ConfiguredGenerator(runtime=local, external=FailingExternal())

    async def consume() -> None:
        async for _ in generator.stream(_request(), _binding()):
            pass

    with pytest.raises(ProviderUnavailable):
        asyncio.run(consume())
    assert local.called is False


def test_the_http_client_disables_redirects_and_environment_proxies() -> None:
    runtime = OpenAICompatibleRuntime(endpoint=_ENDPOINT)
    client = runtime._http()
    assert client.follow_redirects is False
    assert client.trust_env is False
    import asyncio

    asyncio.run(runtime.close())
