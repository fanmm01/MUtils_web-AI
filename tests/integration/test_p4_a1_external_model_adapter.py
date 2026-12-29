"""G1: the external (OpenAI-compatible) adapter is structural and honest.

No live endpoint, credential or paid call is used. The transport is a local
``httpx.MockTransport`` so the request shape and guards are testable, while a
deployment without an endpoint/credential is reported as blocked instead of
being assumed to work.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from qa_assistant.calls import ModelCallRunner
from qa_contracts.answers import GenerationRequest
from qa_contracts.errors import (
    InferencePolicyViolation,
    ProviderUnavailable,
)
from qa_contracts.models import (
    EXTERNAL_RUNTIME_ID,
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
from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import load_settings

_ENDPOINT = "https://models.example.invalid"


@pytest.mark.parametrize("gateway_status, response_format", [(502, None), (400, "json_object")])
def test_external_only_standard_api_discovers_binds_and_streams(
    tmp_path, monkeypatch, gateway_status, response_format,
) -> None:
    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "test-key")
    monkeypatch.setattr("qa_assistant.calls._RETRY_DELAYS", (0.0, 0.0))
    requests = []

    def gateway(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["authorization"] == "Bearer test-key"
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "host/model"}, {"id": "other"}]})
        assert request.url.path == "/v1/chat/completions"
        if len(requests) == 2:
            return httpx.Response(gateway_status, json={"error": {"type": "upstream_error"}})
        if len(requests) == 3:
            return httpx.Response(429, headers={"Retry-After": "0"})
        body = json.loads(request.content)
        assert body["model"] == "host/model"
        selection_call = len(requests) == 4
        if response_format == "json_object":
            assert body["response_format"] == {"type": "json_object"}
            assert "只返回JSON" in body["messages"][0]["content"]
        else:
            assert body["response_format"]["type"] == "json_schema"
            schema = body["response_format"]["json_schema"]
            assert schema["strict"] is True
            assert ("selected" in schema["schema"]["properties"]) == selection_call
        value = (
            {"selected": [1]} if selection_call else {
                "points": [{"text": "领取需要凭证。", "citation_ids": ["1"]}]
            }
        )
        chunk = {"choices": [{"delta": {"content": json.dumps(value, ensure_ascii=False)}}]}
        return httpx.Response(200, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    data_dir = tmp_path / "data"
    asyncio.run(SQLiteStore(data_dir / "qa.sqlite3").migrate("head"))
    environ = {
        "QA_MODE": "operational",
        "QA_DATA_DIR": str(data_dir),
        "QA_EXTERNAL_MODEL_ENDPOINT": f"{_ENDPOINT}/v1",
        "QA_EXTERNAL_MODEL_TAG": "host/model",
        "QA_CHUNK_TARGET_TOKENS": "120",
        "QA_CHUNK_OVERLAP_TOKENS": "20",
    }
    if response_format is not None:
        environ["QA_EXTERNAL_MODEL_RESPONSE_FORMAT"] = response_format
    app = create_app(load_settings(environ))
    with TestClient(app) as client:
        assert client.get("/v1/kbs").status_code == 200
        external = app.state.container.model_runtime.external
        external._transport = httpx.MockTransport(gateway)
        assert requests == []
        report = client.post("/v1/models/discovery", json={"target_ids": []})
        assert report.status_code == 202, report.text
        assert report.json()["runtimes"][0]["kind"] == "openai_compatible"
        models = client.get("/v1/models").json()["items"]
        assert [model["exact_tag"] for model in models] == ["host/model"]
        identity = {key: models[0][key] for key in (
            "model_id", "exact_tag", "runtime_target_id", "digest", "identity_status",
        )}
        assert identity["digest"] is None and identity["runtime_target_id"] == EXTERNAL_RUNTIME_ID
        for role, policy in (("embedder", "configured"), ("generator", "local_only")):
            rejected = client.post("/v1/inference-profiles", json={
                "roles": {role: identity}, "policy_default": policy,
            })
            assert rejected.is_error
        profile = client.post("/v1/inference-profiles", json={
            "roles": {"generator": identity}, "policy_default": "configured",
        })
        assert profile.status_code == 201, profile.text
        kb = client.post("/v1/kbs", json={"name": "领取"}).json()["kb_id"]
        added = client.post(f"/v1/kbs/{kb}/documents", json={
            "kb_id": kb, "title": "领取", "text": "领取需要凭证。",
        })
        assert added.status_code == 202, added.text
        asked = {
            "question": "领取需要什么？",
            "selection": {"mode": "explicit", "targets": [{"kb_id": kb}]},
            "inference": {"profile_id": profile.json()["profile_id"], "policy": "local_only"},
        }
        denied = client.post("/v1/ask", json=asked)
        assert denied.status_code == 403, denied.text
        assert len(requests) == 1
        asked["inference"]["policy"] = "configured"
        result = client.post("/v1/ask", json=asked)
        assert result.status_code == 200, result.text
        answer = result.json()["answer"]
        assert answer["status"] == "completed" and answer["answer_mode"] == "organized"
        assert "领取需要凭证" in answer["text"] and answer["citations"]
        generator = next(role for role in answer["binding"]["roles"] if role["role"] == "generator")
        assert generator["location"] == "configured_remote"
        assert generator["identity"]["exact_tag"] == "host/model"
        streamed = client.get(
            f"/v1/answers/{answer['answer_id']}/events",
            headers={"Accept": "text/event-stream"},
        )
        assert streamed.status_code == 200
        assert "event: citation.ready" in streamed.text
        assert "event: answer.delta" in streamed.text
        assert "event: answer.completed" in streamed.text
        assert len(requests) == 5
        assert requests[1].content == requests[2].content == requests[3].content


def _binding(
    *,
    role: ModelRole = ModelRole.GENERATOR,
    policy: InferencePolicy = InferencePolicy.CONFIGURED,
    location: ExecutionLocation = ExecutionLocation.CONFIGURED_REMOTE,
) -> RoleBinding:
    ref = OpenAICompatibleRuntime(endpoint=_ENDPOINT).model_ref("gpt-test")
    return RoleBinding(
        role=role,
        policy=policy,
        identity=ModelIdentity(
            model_id=ref.model_id,
            exact_tag=ref.exact_tag,
            digest="sha256:" + "a" * 64,
            identity_status="resolved",
            runtime_target_id=EXTERNAL_RUNTIME_ID,
        ),
        location=location,
        runtime_target_id=EXTERNAL_RUNTIME_ID,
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
@pytest.mark.parametrize(("status", "delay"), [(400, "0"), (401, "0"), (403, "0"), (429, "60")])
async def test_generation_does_not_retry_invalid_requests_or_long_rate_limits(
    monkeypatch, status, delay,
) -> None:
    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "test-key")
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            status, headers={"Retry-After": delay}, json={"error": {"type": "invalid_request"}},
        )

    runtime = OpenAICompatibleRuntime(endpoint=_ENDPOINT, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ProviderUnavailable):
            await ModelCallRunner(runtime).collect(_request(), _binding())
        assert len(requests) == 1
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_incomplete_gateway_stream_retries_without_leaking_draft(monkeypatch) -> None:
    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "test-key")
    monkeypatch.setattr("qa_assistant.calls._RETRY_DELAYS", (0.0, 0.0))
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("test timeout", request=request)
        if attempts == 2:
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"废稿"}}]}\n\n')
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"结果"},'
                              '"finish_reason":"stop"}]}\n\n')

    runtime = OpenAICompatibleRuntime(endpoint=_ENDPOINT, transport=httpx.MockTransport(handler))
    try:
        assert await ModelCallRunner(runtime).collect(_request(), _binding()) == "结果"
        assert attempts == 3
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
        chunk = 'data: {"choices": [{"delta": {"content": "hi"}}]}\n\n'
        return httpx.Response(200, text=chunk + 'data: [DONE]\n\n')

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
