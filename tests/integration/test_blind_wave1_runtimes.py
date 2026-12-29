"""1-to-1 regression tests for Wave 1 Worker C (web_fetch, openai_compatible, ollama).

Covers:
- B-P1-24: web_fetch SSRF checks (IPv6 site-local fec0::/10, ipv4_mapped, special IPs)
- B-P1-26: OpenAICompatibleRuntime._check_identity allow-list, revision, target consistency
- B-P2-24: OpenAICompatibleRuntime bounded response reading (request, non-stream, SSE)
- B-P1-36: OllamaInstaller.start authorization, plan/preview/confirmation & expiry checks
- B-P2-20: OllamaInstaller.reconcile pagination beyond the 200-model first page
- B-P2-23: Ollama _float_vector bool & OverflowError rejection
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import AsyncIterator, Mapping
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from qa_contracts.answers import GenerationRequest
from qa_contracts.base import utc_now
from qa_contracts.errors import (
    Conflict,
    ModelChanged,
    ModelUnavailable,
    PermissionDenied,
    ProviderUnavailable,
    ValidationFailed,
)
from qa_contracts.models import (
    EXTERNAL_RUNTIME_ID,
    AccessScope,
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
    OllamaInstaller,
    OllamaRuntime,
    _float_vector,
    _UnembeddableInput,
)
from qa_infrastructure.openai_compatible import OpenAICompatibleRuntime
from qa_infrastructure.web_fetch import (
    _is_public_address,
    _public_addresses,
    canonical_url,
    fetch_public_html,
)

_ENDPOINT = "https://models.example.invalid"
_OLLAMA_ENDPOINT = "http://127.0.0.1:11434"
_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _gen_request() -> GenerationRequest:
    return GenerationRequest(
        generation_id="g1",
        answer_id="a1",
        session_id="s1",
        scope_revision=0,
        inference_revision=0,
        binding_id="b1",
        question="q",
        prompt="Reply OK.",
        max_tokens=16,
    )


def _remote_binding(
    *,
    role: ModelRole = ModelRole.GENERATOR,
    runtime_target_id: str | None = EXTERNAL_RUNTIME_ID,
    identity_target_id: str | None = EXTERNAL_RUNTIME_ID,
    exact_tag: str = "gpt-test",
    model_id: str | None = None,
    deployment_revision: str | None = None,
) -> RoleBinding:
    return RoleBinding(
        role=role,
        policy=InferencePolicy.CONFIGURED,
        location=ExecutionLocation.CONFIGURED_REMOTE,
        runtime_target_id=runtime_target_id,
        identity=ModelIdentity(
            model_id=model_id or f"{identity_target_id}:{exact_tag}",
            exact_tag=exact_tag,
            runtime_target_id=identity_target_id,
            deployment_revision=deployment_revision,
        ),
    )


class _ChunkedStream(httpx.AsyncByteStream):
    """Async byte stream that tracks how many chunks were actually pulled."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.pulled = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.pulled += 1
            yield chunk


class _OllamaTransport:
    def __init__(self, *, tags: list[dict[str, Any]] | None = None) -> None:
        self.tags = tags if tags is not None else []
        self.get_calls: list[str] = []
        self.post_responses: dict[str, Mapping[str, Any]] = {}

    async def get(self, url: str) -> Mapping[str, Any]:
        self.get_calls.append(url)
        if url.endswith("/api/tags"):
            return {"models": self.tags}
        raise ProviderUnavailable("unrecorded GET")

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        if url in self.post_responses:
            return self.post_responses[url]
        raise ProviderUnavailable("unrecorded POST")

    async def stream_json(self, url: str, body: Mapping[str, Any]):
        raise ProviderUnavailable("unrecorded stream")
        yield  # pragma: no cover


class _AllowGuard:
    async def check(self, binding: RoleBinding) -> None:
        return None


def _ollama_target(target_id: str = "ollama") -> RuntimeTarget:
    return RuntimeTarget(target_id=target_id, kind=RuntimeKind.OLLAMA)


# ---------------------------------------------------------------------------
# B-P1-24: web_fetch SSRF protection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocked_ip",
    [
        "fec0::1",
        "fec0::ffff",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:100.64.0.1",
        "fe80::1",
        "fc00::1",
        "fd12:3456:789a::1",
        "::1",
        "::",
        "ff02::1",
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "2002:7f00:0001::",
    ],
)
async def test_b_p1_24_public_addresses_rejects_site_local_mapped_and_special_ips(
    monkeypatch: pytest.MonkeyPatch, blocked_ip: str
) -> None:
    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(host: str, port: int, **kwargs: Any):
        family = socket.AF_INET6 if ":" in blocked_ip else socket.AF_INET
        sockaddr = (blocked_ip, port, 0, 0) if family == socket.AF_INET6 else (blocked_ip, port)
        return [(family, socket.SOCK_STREAM, 0, "", sockaddr)]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(ValidationFailed):
        await _public_addresses(canonical_url("https://example.invalid/doc"))


@pytest.mark.asyncio
async def test_b_p1_24_rejects_mixed_public_and_site_local_and_allows_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()

    async def fake_mixed(host: str, port: int, **kwargs: Any):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port)),
            (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("fec0::1", port, 0, 0)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", fake_mixed)
    with pytest.raises(ValidationFailed):
        await _public_addresses(canonical_url("https://example.invalid/doc"))

    async def fake_public(host: str, port: int, **kwargs: Any):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port)),
            (
                socket.AF_INET6,
                socket.SOCK_STREAM,
                0,
                "",
                ("2606:2800:220:1:248:1893:25c8:1946", port, 0, 0),
            ),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", fake_public)
    ips = await _public_addresses(canonical_url("https://example.invalid/doc"))
    assert ips == ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]

    # Direct verification that ipv4_mapped is explicitly re-checked even if an
    # outer IPv6 wrapper claimed is_global=True.
    synthetic = SimpleNamespace(
        is_global=True,
        is_private=False,
        is_loopback=False,
        is_link_local=False,
        is_unspecified=False,
        is_multicast=False,
        is_reserved=False,
        is_site_local=False,
        scope_id=None,
        ipv4_mapped=ipaddress.IPv4Address("127.0.0.1"),
        sixtofour=None,
        teredo=None,
    )
    assert _is_public_address(synthetic) is False  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_b_p1_24_fetch_public_html_blocks_literal_fec0_ipv6() -> None:
    with pytest.raises(ValidationFailed):
        await fetch_public_html(canonical_url("http://[fec0::1]/secret"))


# ---------------------------------------------------------------------------
# B-P1-26: OpenAICompatibleRuntime._check_identity bypass prevention
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b_p1_26_foreign_runtime_target_cannot_bypass_model_tag_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "test-key")
    called = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    runtime = OpenAICompatibleRuntime(
        endpoint=_ENDPOINT,
        model_tag="allowed-model",
        streaming=False,
        transport=httpx.MockTransport(handler),
    )
    try:
        foreign_gen = _remote_binding(
            role=ModelRole.GENERATOR,
            runtime_target_id="foreign-target",
            identity_target_id="foreign-target",
            exact_tag="forbidden-model",
        )
        with pytest.raises(ModelUnavailable):
            async for _ in runtime.stream(_gen_request(), foreign_gen):
                pass

        foreign_embed = _remote_binding(
            role=ModelRole.EMBEDDER,
            runtime_target_id="foreign-target",
            identity_target_id="foreign-target",
            exact_tag="forbidden-model",
        )
        with pytest.raises(ModelUnavailable):
            await runtime.embed("forbidden-model", ["hello"], foreign_embed)
        assert called == 0
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_b_p1_26_foreign_runtime_target_cannot_bypass_deployment_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "test-key")
    called = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}]})

    runtime = OpenAICompatibleRuntime(
        endpoint=_ENDPOINT,
        embedding_revisions={"emb": "rev-2"},
        transport=httpx.MockTransport(handler),
    )
    try:
        for bad_revision in (None, "rev-1"):
            binding = _remote_binding(
                role=ModelRole.EMBEDDER,
                runtime_target_id="foreign-target",
                identity_target_id="foreign-target",
                exact_tag="emb",
                deployment_revision=bad_revision,
            )
            with pytest.raises(ModelChanged):
                await runtime.embed("emb", ["hello"], binding)
        assert called == 0
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_b_p1_26_enforces_runtime_target_consistency_and_model_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "test-key")
    called = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    runtime = OpenAICompatibleRuntime(
        endpoint=_ENDPOINT,
        streaming=False,
        transport=httpx.MockTransport(handler),
    )
    try:
        # Mismatched binding.runtime_target_id vs binding.identity.runtime_target_id
        # (bypassing Pydantic construction via model_copy)
        mismatched = _remote_binding(
            runtime_target_id="foreign-a",
            identity_target_id="foreign-a",
            model_id="foreign-a:gpt-test",
        ).model_copy(update={"runtime_target_id": "foreign-b"})
        with pytest.raises(ModelChanged):
            async for _ in runtime.stream(_gen_request(), mismatched):
                pass

        # Missing binding.runtime_target_id
        missing_target = _remote_binding(
            runtime_target_id=None,
            identity_target_id=None,
            model_id="None:gpt-test",
        )
        with pytest.raises(ModelChanged):
            async for _ in runtime.stream(_gen_request(), missing_target):
                pass

        # Foreign runtime_target_id cannot replay a pinned model_id from another endpoint
        stale_pin = _remote_binding(
            runtime_target_id="foreign-target",
            identity_target_id="foreign-target",
            exact_tag="gpt-test",
            model_id=f"{EXTERNAL_RUNTIME_ID}:{'0' * 64}",
        )
        with pytest.raises(ModelChanged):
            async for _ in runtime.stream(_gen_request(), stale_pin):
                pass

        # Legacy synthetic "<target>:<tag>" identity on default EXTERNAL_RUNTIME_ID
        # must also be rejected unconditionally (no escape hatch).
        legacy_synthetic = _remote_binding(
            runtime_target_id="remote",
            identity_target_id="remote",
            exact_tag="gpt-test",
            model_id="remote:gpt-test",
        )
        with pytest.raises(ModelChanged):
            async for _ in runtime.stream(_gen_request(), legacy_synthetic):
                pass
        legacy_embed = _remote_binding(
            role=ModelRole.EMBEDDER,
            runtime_target_id="remote",
            identity_target_id="remote",
            exact_tag="gpt-test",
            model_id="remote:gpt-test",
        )
        with pytest.raises(ModelChanged):
            await runtime.embed("gpt-test", ["hello"], legacy_embed)

        # Binding pinned to a different endpoint's SHA-256 model_id is rejected.
        other_endpoint_ref = OpenAICompatibleRuntime(
            endpoint="https://other.example.invalid"
        ).model_ref("gpt-test")
        other_endpoint_binding = _remote_binding(
            runtime_target_id=EXTERNAL_RUNTIME_ID,
            identity_target_id=EXTERNAL_RUNTIME_ID,
            exact_tag="gpt-test",
            model_id=other_endpoint_ref.model_id,
        )
        with pytest.raises(ModelChanged):
            async for _ in runtime.stream(_gen_request(), other_endpoint_binding):
                pass

        # Same target_id with wrong model_id
        wrong_id = _remote_binding(
            runtime_target_id=EXTERNAL_RUNTIME_ID,
            identity_target_id=EXTERNAL_RUNTIME_ID,
            exact_tag="gpt-test",
            model_id=f"{EXTERNAL_RUNTIME_ID}:{'f' * 64}",
        )
        with pytest.raises(ModelChanged):
            async for _ in runtime.stream(_gen_request(), wrong_id):
                pass

        # Named target strictly rejects foreign runtime_target_id
        named = OpenAICompatibleRuntime(
            endpoint=_ENDPOINT,
            target_id="named-provider",
            streaming=False,
            transport=httpx.MockTransport(handler),
        )
        try:
            foreign_for_named = _remote_binding(
                runtime_target_id="other-provider",
                identity_target_id="other-provider",
                exact_tag="gpt-test",
                model_id="other-provider:gpt-test",
            )
            with pytest.raises(ModelChanged):
                async for _ in named.stream(_gen_request(), foreign_for_named):
                    pass
        finally:
            await named.close()
        assert called == 0

        # Valid model_ref succeeds
        ref = runtime.model_ref("gpt-test")
        valid = _remote_binding(
            runtime_target_id=ref.runtime_target_id,
            identity_target_id=ref.runtime_target_id,
            exact_tag=ref.exact_tag,
            model_id=ref.model_id,
            deployment_revision=ref.deployment_revision,
        )
        assert [f.text async for f in runtime.stream(_gen_request(), valid)] == ["ok"]
        assert called == 1
    finally:
        await runtime.close()


# ---------------------------------------------------------------------------
# B-P2-24: OpenAICompatibleRuntime bounded response reading
# ---------------------------------------------------------------------------


def test_b_p2_24_rejects_non_positive_max_response_bytes() -> None:
    with pytest.raises(ValueError, match="max_response_bytes"):
        OpenAICompatibleRuntime(endpoint=_ENDPOINT, max_response_bytes=0)


@pytest.mark.asyncio
async def test_b_p2_24_request_enforces_max_response_bytes_for_list_and_embed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "test-key")
    stream_ref: list[_ChunkedStream] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            # No Content-Length header; chunked streaming exceeds 128 bytes early.
            stream = _ChunkedStream([b'{"data": [{"id": "' + b"a" * 80] * 10)
            stream_ref.append(stream)
            return httpx.Response(200, stream=stream)
        # Embeddings response with explicit oversized Content-Length.
        oversized = b'{"data": [{"index": 0, "embedding": [' + b"1," * 200 + b"1]}]}"
        return httpx.Response(200, content=oversized)

    runtime = OpenAICompatibleRuntime(
        endpoint=_ENDPOINT,
        max_response_bytes=128,
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(ProviderUnavailable, match="exceeded size limit"):
            await runtime.list_models()
        # Stopped reading as soon as cumulative bytes exceeded 128 bytes.
        assert stream_ref[0].pulled < 10

        ref = runtime.model_ref("emb")
        binding = _remote_binding(
            role=ModelRole.EMBEDDER,
            runtime_target_id=ref.runtime_target_id,
            identity_target_id=ref.runtime_target_id,
            exact_tag=ref.exact_tag,
            model_id=ref.model_id,
        )
        with pytest.raises(ProviderUnavailable, match="exceeded size limit"):
            await runtime.embed("emb", ["x"], binding)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_b_p2_24_non_streaming_chat_enforces_max_response_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "test-key")
    stream = _ChunkedStream([b'{"choices":[{"message":{"content":"' + b"x" * 70] * 5)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=stream,
        )

    runtime = OpenAICompatibleRuntime(
        endpoint=_ENDPOINT,
        streaming=False,
        max_response_bytes=128,
        transport=httpx.MockTransport(handler),
    )
    try:
        ref = runtime.model_ref("gpt-test")
        binding = _remote_binding(
            runtime_target_id=ref.runtime_target_id,
            identity_target_id=ref.runtime_target_id,
            exact_tag=ref.exact_tag,
            model_id=ref.model_id,
        )
        with pytest.raises(ProviderUnavailable, match="exceeded size limit"):
            async for _ in runtime.stream(_gen_request(), binding):
                pass
        assert stream.pulled < 5
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_b_p2_24_streaming_sse_enforces_max_response_bytes_even_without_newlines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "test-key")

    # Case 1: Single gigantic line with NO newlines (would defeat aiter_lines()).
    no_newline_stream = _ChunkedStream([b"data: " + b"x" * 60] * 10)
    runtime_single = OpenAICompatibleRuntime(
        endpoint=_ENDPOINT,
        streaming=True,
        max_response_bytes=128,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=no_newline_stream)),
    )
    try:
        ref = runtime_single.model_ref("gpt-test")
        binding = _remote_binding(
            runtime_target_id=ref.runtime_target_id,
            identity_target_id=ref.runtime_target_id,
            exact_tag=ref.exact_tag,
            model_id=ref.model_id,
        )
        with pytest.raises(ProviderUnavailable, match="exceeded size limit"):
            async for _ in runtime_single.stream(_gen_request(), binding):
                pass
        assert no_newline_stream.pulled < 10
    finally:
        await runtime_single.close()

    # Case 2: Multi-line SSE stream split across multi-byte UTF-8 and CRLF within cap succeeds.
    payload_bytes = (
        'data: {"choices":[{"delta":{"content":"你好"}}]}\r\n'
        'data: {"choices":[{"delta":{"content":"世界"},"finish_reason":"stop"}]}\r\n'
        "data: [DONE]\r\n"
    ).encode()
    # Split mid-UTF-8 character and mid-CRLF to exercise incremental decoding.
    split_chunks = [payload_bytes[i : i + 7] for i in range(0, len(payload_bytes), 7)]
    runtime_ok = OpenAICompatibleRuntime(
        endpoint=_ENDPOINT,
        streaming=True,
        max_response_bytes=len(payload_bytes),
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, stream=_ChunkedStream(split_chunks))
        ),
    )
    try:
        ref = runtime_ok.model_ref("gpt-test")
        binding = _remote_binding(
            runtime_target_id=ref.runtime_target_id,
            identity_target_id=ref.runtime_target_id,
            exact_tag=ref.exact_tag,
            model_id=ref.model_id,
        )
        fragments = [f.text async for f in runtime_ok.stream(_gen_request(), binding)]
        assert fragments == ["你好", "世界"]
    finally:
        await runtime_ok.close()


# ---------------------------------------------------------------------------
# B-P1-36: OllamaInstaller.start authorization, plan, confirmation & expiry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b_p1_36_installer_start_validates_access_plan_preview_and_confirmation() -> None:
    transport = _OllamaTransport(tags=[{"name": "m:1", "digest": _DIGEST_A, "size": 100}])
    target = _ollama_target()
    runtime = OllamaRuntime(
        targets=[target], endpoints={"ollama": _OLLAMA_ENDPOINT}, transport=transport
    )
    installer = OllamaInstaller(
        targets=[target],
        endpoints={"ollama": _OLLAMA_ENDPOINT},
        transport=transport,
        runtime=runtime,
    )
    now = utc_now()
    preview = InstallPreview(
        preview_id="prev-1",
        target_id="ollama",
        target_location=ExecutionLocation.LOCAL,
        model_ref="m:1",
        preview_hash="hash-1",
        principal_id="admin",
        created_at=now,
        expires_at=now + timedelta(minutes=10),
    )
    plan = InstallPlan(preview_id="prev-1", target_id="ollama", model_ref="m:1")
    confirmation = InstallConfirmation(
        preview_id="prev-1", preview_hash="hash-1", confirmed=True
    )
    admin = AccessScope(principal_id="admin", can_manage_models=True)

    # 1. Missing can_manage_models permission
    with pytest.raises(PermissionDenied):
        await installer.start(
            plan,
            preview,
            confirmation,
            AccessScope(principal_id="admin", can_manage_models=False),
            "",
            "",
        )

    # 2. Mismatched plan.preview_id
    with pytest.raises(ValidationFailed):
        await installer.start(
            InstallPlan(preview_id="prev-other", target_id="ollama", model_ref="m:1"),
            preview,
            confirmation,
            admin,
            "",
            "",
        )

    # 3. Preview owned by another principal
    with pytest.raises(PermissionDenied):
        await installer.start(
            plan,
            preview,
            confirmation,
            AccessScope(principal_id="other-admin", can_manage_models=True),
            "",
            "",
        )

    # 4. Expired preview
    expired = preview.model_copy(
        update={
            "created_at": now - timedelta(minutes=20),
            "expires_at": now - timedelta(minutes=1),
        }
    )
    with pytest.raises(Conflict):
        await installer.start(plan, expired, confirmation, admin, "", "")

    # 5. Confirmation preview_id / preview_hash mismatch
    with pytest.raises(Conflict):
        await installer.start(
            plan,
            preview,
            InstallConfirmation(preview_id="prev-1", preview_hash="wrong", confirmed=True),
            admin,
            "",
            "",
        )
    with pytest.raises(Conflict):
        await installer.start(
            plan,
            preview,
            InstallConfirmation(preview_id="wrong", preview_hash="hash-1", confirmed=True),
            admin,
            "",
            "",
        )

    # 6. Resolved expected_identity with digest drift raises ModelChanged
    resolved_preview = preview.model_copy(
        update={
            "identity_status": "resolved",
            "expected_identity": ModelIdentity(
                model_id="ollama:m:1",
                exact_tag="m:1",
                digest=_DIGEST_B,
                identity_status="resolved",
                runtime_target_id="ollama",
            ),
        }
    )
    with pytest.raises(ModelChanged):
        await installer.start(plan, resolved_preview, confirmation, admin, "", "")

    # 7. Resolved expected_identity without runtime fails closed (unobserved)
    installer_no_runtime = OllamaInstaller(
        targets=[target], endpoints={"ollama": _OLLAMA_ENDPOINT}, transport=transport
    )
    with pytest.raises(ModelChanged):
        await installer_no_runtime.start(plan, resolved_preview, confirmation, admin, "", "")

    # 8. Valid unresolved preview succeeds
    handle = await installer.start(plan, preview, confirmation, admin, "", "")
    assert handle.target_id == "ollama" and handle.model_ref == "m:1"

    # 9. Valid resolved preview with matching live digest succeeds
    matching_resolved = preview.model_copy(
        update={
            "identity_status": "resolved",
            "expected_identity": ModelIdentity(
                model_id="ollama:m:1",
                exact_tag="m:1",
                digest=_DIGEST_A,
                identity_status="resolved",
                runtime_target_id="ollama",
            ),
        }
    )
    handle2 = await installer.start(plan, matching_resolved, confirmation, admin, "", "")
    assert handle2.target_id == "ollama" and handle2.model_ref == "m:1"


# ---------------------------------------------------------------------------
# B-P2-20: OllamaInstaller.reconcile pagination beyond 200 models
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b_p2_20_installer_reconcile_paginates_past_200_models() -> None:
    tags = [
        {"name": f"model-{idx:03d}:latest", "digest": _DIGEST_A, "size": 1000 + idx}
        for idx in range(425)
    ]
    transport = _OllamaTransport(tags=tags)
    target = _ollama_target()
    runtime = OllamaRuntime(
        targets=[target], endpoints={"ollama": _OLLAMA_ENDPOINT}, transport=transport
    )
    installer = OllamaInstaller(
        targets=[target],
        endpoints={"ollama": _OLLAMA_ENDPOINT},
        transport=transport,
        runtime=runtime,
    )

    # 201st model (index 200, second page)
    plan_201 = InstallPlan(preview_id="p", target_id="ollama", model_ref="model-200:latest")
    handle_201 = TransferHandle(handle_id="h201", target_id="ollama", model_ref="model-200:latest")
    state_201 = await installer.reconcile(plan_201, handle_201)
    assert state_201.phase == "completed"
    assert state_201.outcome_unknown is False
    assert state_201.bytes_downloaded == 1200

    # 425th model (index 424, third page)
    plan_425 = InstallPlan(preview_id="p", target_id="ollama", model_ref="model-424:latest")
    handle_425 = TransferHandle(handle_id="h425", target_id="ollama", model_ref="model-424:latest")
    state_425 = await installer.reconcile(plan_425, handle_425)
    assert state_425.phase == "completed"
    assert state_425.outcome_unknown is False
    assert state_425.bytes_downloaded == 1424

    # Missing model stays outcome_unknown after exhausting all pages
    missing = await installer.reconcile(
        InstallPlan(preview_id="p", target_id="ollama", model_ref="absent:latest"),
        TransferHandle(handle_id="h-miss", target_id="ollama", model_ref="absent:latest"),
    )
    assert missing.outcome_unknown is True

    # Guard against a stub runtime that ignores cursor and repeats page 1
    class _StuckCursorRuntime:
        def __init__(self) -> None:
            self.calls = 0

        async def list_models(self, t: RuntimeTarget, query: ModelQuery) -> list[ModelRef]:
            self.calls += 1
            return [
                ModelRef(
                    model_id=f"ollama:m-{i}",
                    runtime_target_id="ollama",
                    exact_tag=f"m-{i}",
                )
                for i in range(200)
            ]

    stuck_runtime = _StuckCursorRuntime()
    stuck_installer = OllamaInstaller(
        targets=[target],
        endpoints={"ollama": _OLLAMA_ENDPOINT},
        transport=transport,
        runtime=stuck_runtime,  # type: ignore[arg-type]
    )
    stuck_state = await stuck_installer.reconcile(
        InstallPlan(preview_id="p", target_id="ollama", model_ref="absent:latest"),
        TransferHandle(handle_id="h-stuck", target_id="ollama", model_ref="absent:latest"),
    )
    assert stuck_state.outcome_unknown is True
    assert stuck_runtime.calls == 2


# ---------------------------------------------------------------------------
# B-P2-23: Ollama _float_vector rejects bool and OverflowError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_vector",
    [
        [True, 0.5],
        [False],
        [0.5, True],
        [10**400],
        [-10**400, 1.0],
        ["1.0"],
        [None],
    ],
)
def test_b_p2_23_float_vector_rejects_bool_overflow_and_strings(bad_vector: list[Any]) -> None:
    with pytest.raises(ProviderUnavailable) as exc_info:
        _float_vector(bad_vector)
    assert not isinstance(exc_info.value, _UnembeddableInput)


def test_b_p2_23_float_vector_preserves_valid_and_nonfinite_distinction() -> None:
    assert _float_vector([1, 2.5, -3]) == [1.0, 2.5, -3.0]
    with pytest.raises(_UnembeddableInput):
        _float_vector([float("nan"), 1.0])
    with pytest.raises(_UnembeddableInput):
        _float_vector([float("inf")])


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_vector", [[True, 0.5], [10**400, 0.5]])
async def test_b_p2_23_ollama_embed_rejects_bool_and_overflow_as_provider_unavailable(
    bad_vector: list[Any],
) -> None:
    transport = _OllamaTransport()
    transport.post_responses[f"{_OLLAMA_ENDPOINT}/api/embed"] = {"embeddings": [bad_vector]}
    target = _ollama_target()
    runtime = OllamaRuntime(
        targets=[target],
        endpoints={"ollama": _OLLAMA_ENDPOINT},
        transport=transport,
        guard=_AllowGuard(),  # type: ignore[arg-type]
    )
    binding = RoleBinding(
        role=ModelRole.EMBEDDER,
        policy=InferencePolicy.LOCAL_ONLY,
        location=ExecutionLocation.LOCAL,
        runtime_target_id="ollama",
        identity=ModelIdentity(
            model_id="ollama:embed:1",
            exact_tag="embed:1",
            digest=_DIGEST_A,
            identity_status="resolved",
            runtime_target_id="ollama",
        ),
    )
    with pytest.raises(ProviderUnavailable):
        await runtime.embed("embed:1", ["hello"], binding)
    # Must NOT be silently masked as None by embed_isolating
    with pytest.raises(ProviderUnavailable):
        await runtime.embed_isolating("embed:1", ["hello"], binding)
