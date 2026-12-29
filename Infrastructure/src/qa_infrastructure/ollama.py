"""Ollama HTTP adapter for allow-listed local runtime targets.

The adapter does no discovery, model load, or download during construction.
Only ``probe``/``list_models``/``inspect`` and explicitly requested inference
methods perform requests. Endpoints are resolved from server-owned target IDs;
clients never provide a URL, path, credential, or proxy.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol

import httpx

from qa_contracts.answers import DraftFragment, GenerationRequest
from qa_contracts.base import utc_now
from qa_contracts.errors import (
    Conflict,
    ErrorDetail,
    InferencePolicyViolation,
    ModelCapabilityMissing,
    ModelChanged,
    ModelUnavailable,
    PermissionDenied,
    ProviderUnavailable,
    TransientProviderError,
    ValidationFailed,
)
from qa_contracts.model_ports import authorize_discovery
from qa_contracts.models import (
    AccessScope,
    CancelResult,
    DiscoveryReport,
    DiscoveryRequest,
    ExecutionLocation,
    InferencePolicy,
    InstallConfirmation,
    InstallPlan,
    InstallPreview,
    InstallRequest,
    ModelIdentity,
    ModelQuery,
    ModelRef,
    ModelRole,
    RoleBinding,
    RuntimeKind,
    RuntimeStatus,
    RuntimeTarget,
    TransferHandle,
    TransferState,
    authorize_role_binding,
)

from .provider_failures import provider_response_error, provider_transport_error


class _MissingLocalModel(ModelUnavailable):
    """The show endpoint explicitly reported an absent local model."""


class _UnembeddableInput(ProviderUnavailable):
    """The runtime rejected an input because its vector is non-finite."""


@dataclass(frozen=True, slots=True)
class OllamaEndpoint:
    """Server-configured endpoint; not part of any request DTO."""

    target: RuntimeTarget
    base_url: str


class OllamaTransport(Protocol):
    async def get(self, url: str) -> Mapping[str, Any]: ...

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def stream_json(
        self, url: str, body: Mapping[str, Any]
    ) -> AsyncIterator[Mapping[str, Any]]: ...


class HttpxOllamaTransport:
    """Bounded HTTP transport with proxies and redirects disabled."""

    def __init__(self, *, timeout: float = 30.0) -> None:
        self._client = httpx.AsyncClient(
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )

    async def get(self, url: str) -> Mapping[str, Any]:
        try:
            response = await self._client.get(url)
        except httpx.HTTPError as exc:
            # A raw httpx error escapes every ``except APIError`` handler and
            # kills the worker loop; transport failures are provider failures.
            raise provider_transport_error(exc, "runtime request failed") from exc
        return _response_json(response)

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        try:
            response = await self._client.post(url, json=dict(body))
        except httpx.HTTPError as exc:
            raise provider_transport_error(exc, "runtime request failed") from exc
        return _response_json(response)

    async def _stream(self, url: str, body: Mapping[str, Any]):
        try:
            async with self._client.stream("POST", url, json=dict(body)) as response:
                if response.status_code >= 400:
                    # Error bodies may contain private runtime information. Read
                    # a bounded excerpt only to classify a few known causes;
                    # never expose the arbitrary upstream body to HTTP clients.
                    error_bytes = bytearray()
                    async for block in response.aiter_bytes():
                        error_bytes.extend(block[: max(0, 8192 - len(error_bytes))])
                        if len(error_bytes) >= 8192:
                            break
                    error_text = error_bytes.decode("utf-8", errors="replace").casefold()
                    if any(
                        phrase in error_text
                        for phrase in (
                            "requires more system memory",
                            "out of memory",
                            "insufficient memory",
                            "unable to allocate",
                            "not enough memory",
                        )
                    ):
                        raise ProviderUnavailable("model_memory_insufficient")
                _raise_status(response)
                async for line in response.aiter_lines():
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise ProviderUnavailable(
                            "runtime returned invalid streaming JSON"
                        ) from exc
                    if isinstance(parsed, dict):
                        yield parsed
        except httpx.HTTPError as exc:
            raise provider_transport_error(exc, "runtime request failed") from exc

    def stream_json(self, url: str, body: Mapping[str, Any]):
        return self._stream(url, body)

    async def close(self) -> None:
        await self._client.aclose()


class InferenceGuard:
    """Validate the server binding and current runtime identity before every call."""

    def __init__(
        self,
        *,
        targets: list[RuntimeTarget],
        runtime: OllamaRuntime,
        access: AccessScope | None = None,
    ) -> None:
        self._targets = list(targets)
        self._runtime = runtime
        self._access = access

    async def check(self, binding: RoleBinding) -> None:
        if self._access is not None and (
            not self._access.allowed_policies or binding.policy not in self._access.allowed_policies
        ):
            raise InferencePolicyViolation(binding.role.value)
        target = next(
            (
                item
                for item in self._targets
                if item.configured and item.target_id == binding.runtime_target_id
            ),
            None,
        )
        if target is None or target.kind != RuntimeKind.OLLAMA:
            raise ModelCapabilityMissing(binding.role.value)
        if (
            binding.policy == InferencePolicy.LOCAL_ONLY
            and target.location != ExecutionLocation.LOCAL
        ):
            raise InferencePolicyViolation(binding.role.value)
        ref = ModelRef(
            model_id=binding.identity.model_id,
            runtime_target_id=target.target_id,
            exact_tag=binding.identity.exact_tag,
            identity_status=binding.identity.identity_status,
            digest=binding.identity.digest,
        )
        observed = await self._runtime.inspect(ref)
        current = ModelIdentity(
            model_id=observed.model_id,
            exact_tag=observed.exact_tag,
            digest=observed.digest,
            identity_status=observed.identity_status,
            runtime_target_id=observed.runtime_target_id,
        )
        authorize_role_binding(binding, self._targets, current)


class OllamaDiscovery:
    """Read-only discovery over server-owned endpoints."""

    def __init__(
        self,
        *,
        targets: list[RuntimeTarget],
        endpoints: Mapping[str, str],
        runtime: OllamaRuntime,
    ) -> None:
        self._targets = list(targets)
        self._endpoints = _validate_endpoints(targets, endpoints)
        self._runtime = runtime

    async def discover(
        self,
        request: DiscoveryRequest,
        targets: list[RuntimeTarget] | None = None,
        access: AccessScope | None = None,
    ) -> DiscoveryReport:
        if access is None:
            raise PermissionDenied("model discovery")
        configured_targets = self._targets if targets is None else targets
        allowed = authorize_discovery(request, configured_targets, access)
        statuses: list[RuntimeStatus] = []
        for target in allowed:
            if target.kind != RuntimeKind.OLLAMA:
                continue
            statuses.append(await self._runtime.probe(target))
        return DiscoveryReport(
            report_id=f"discovery_{__import__('uuid').uuid4().hex}",
            host_id="service-host",
            observed_at=utc_now(),
            runtimes=statuses,
        )


class OllamaRuntime:
    """Ollama tags/show/embed/generate API; never downloads during ordinary calls."""

    def __init__(
        self,
        *,
        targets: list[RuntimeTarget],
        endpoints: Mapping[str, str],
        transport: OllamaTransport | None = None,
        guard: InferenceGuard | None = None,
    ) -> None:
        self._targets = list(targets)
        self._endpoints = _validate_endpoints(targets, endpoints)
        self._transport = transport or HttpxOllamaTransport()
        self._guard = guard

    def set_guard(self, guard: InferenceGuard) -> None:
        """Wire the identity/policy guard after construction (no I/O)."""
        self._guard = guard

    def swap_transport(self, transport: OllamaTransport) -> None:
        """Test seam: replace the HTTP transport; construction stays I/O-free."""
        self._transport = transport

    def _endpoint(self, target_id: str) -> str:
        endpoint = self._endpoints.get(target_id)
        if endpoint is None:
            raise ValidationFailed([ErrorDetail(field="target_id", reason="not allow-listed")])
        return endpoint

    def _target(self, target_id: str) -> RuntimeTarget:
        target = next((item for item in self._targets if item.target_id == target_id), None)
        if target is None or not target.configured or target.kind != RuntimeKind.OLLAMA:
            raise ValidationFailed([ErrorDetail(field="target_id", reason="not an Ollama target")])
        return target

    async def probe(self, target: RuntimeTarget) -> RuntimeStatus:
        configured = self._target(target.target_id)
        if configured != target:
            raise ValidationFailed(
                [
                    ErrorDetail(
                        field="target_id", reason="target does not match server configuration"
                    )
                ]
            )
        base = self._endpoint(target.target_id)
        try:
            body = await self._transport.get(f"{base}/api/version")
            version = _optional_string(body.get("version"))
            return RuntimeStatus(
                target_id=target.target_id,
                kind=RuntimeKind.OLLAMA,
                installed="unknown",
                running="present",
                version=version,
                observed_at=utc_now(),
                diagnostic=None if version else "runtime responded without a version",
            )
        except ProviderUnavailable:
            return RuntimeStatus(
                target_id=target.target_id,
                kind=RuntimeKind.OLLAMA,
                installed="unknown",
                running="absent",
                observed_at=utc_now(),
                diagnostic="runtime is unavailable",
            )

    async def list_models(self, target: RuntimeTarget, query: ModelQuery) -> list[ModelRef]:
        configured = self._target(target.target_id)
        if configured != target:
            raise ValidationFailed(
                [
                    ErrorDetail(
                        field="target_id", reason="target does not match server configuration"
                    )
                ]
            )
        refs = await self._catalog(target)
        if query.runtime_target_id is not None and query.runtime_target_id != target.target_id:
            return []
        # The catalog is returned whole by the runtime (no server-side cursor),
        # so page it locally: a fixed ``[:limit]`` silently hid every model
        # after the first page, making a 201st model undiscoverable and
        # unverifiable forever. The runtime's own order is preserved.
        start = 0
        if query.cursor:
            start = next(
                (index + 1 for index, item in enumerate(refs) if item.model_id == query.cursor),
                len(refs),
            )
        return refs[start : start + query.limit]

    async def _catalog(self, target: RuntimeTarget) -> list[ModelRef]:
        """Read the complete runtime catalog as one page."""
        body = await self._transport.get(f"{self._endpoint(target.target_id)}/api/tags")
        rows = body.get("models")
        if not isinstance(rows, list):
            raise ProviderUnavailable("runtime returned an invalid model list")
        refs: list[ModelRef] = []
        for row in rows:
            if not isinstance(row, Mapping):
                raise ProviderUnavailable("runtime returned an invalid model entry")
            name = _optional_string(row.get("name")) or _optional_string(row.get("model"))
            if not name:
                continue
            digest = _resolved_digest(row.get("digest"))
            model_id = f"{target.target_id}:{name}"
            ref = ModelRef(
                model_id=model_id,
                runtime_target_id=target.target_id,
                exact_tag=name,
                family=_optional_string(row.get("details", {}).get("family"))
                if isinstance(row.get("details"), Mapping)
                else None,
                parameters=_optional_string(row.get("details", {}).get("parameter_size"))
                if isinstance(row.get("details"), Mapping)
                else None,
                quantization=_optional_string(row.get("details", {}).get("quantization_level"))
                if isinstance(row.get("details"), Mapping)
                else None,
                size_bytes=_optional_int(row.get("size")),
                installed="present",
                downloaded="present",
                identity_status="resolved" if digest else "unresolved",
                digest=digest,
            )
            refs.append(ref)
        return refs

    async def inspect(self, ref: ModelRef) -> ModelRef:
        target = self._target(ref.runtime_target_id)
        observed_ref = next(
            (item for item in await self._catalog(target) if item.exact_tag == ref.exact_tag),
            None,
        )
        if observed_ref is None:
            raise ModelUnavailable(ref.model_id, "model is not present in the runtime catalog")
        digest = observed_ref.digest
        if ref.identity_status == "resolved" and (digest is None or digest != ref.digest):
            raise ModelChanged(ref.digest or "unresolved", digest or "unresolved")
        if ref.identity_status != "resolved" and digest is None:
            return ref.model_copy(
                update={
                    "identity_status": "unresolved",
                    "digest": None,
                    "installed": "present",
                    "downloaded": "present",
                }
            )
        return ref.model_copy(
            update={
                "identity_status": "resolved",
                "digest": digest,
                "installed": "present",
                "downloaded": "present",
            }
        )

    async def embed(
        self,
        model: str,
        inputs: list[str],
        binding: RoleBinding,
        *,
        dimensions: int | None = None,
        truncate: bool | None = None,
    ) -> list[list[float]]:
        await self._check(binding, ModelRole.EMBEDDER)
        if not inputs:
            return []
        if model != binding.identity.exact_tag:
            raise ModelChanged(binding.identity.exact_tag, model)
        body: dict[str, Any] = {"model": model, "input": inputs}
        if dimensions is not None:
            body["dimensions"] = dimensions
        if truncate is not None:
            body["truncate"] = truncate
        result = await self._transport.post_json(
            f"{self._endpoint(_binding_target(binding))}/api/embed", body
        )
        embeddings = result.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != len(inputs):
            raise ProviderUnavailable("runtime returned an invalid embedding response")
        parsed = [_float_vector(item) for item in embeddings]
        if any(len(vector) != len(parsed[0]) for vector in parsed):
            raise ProviderUnavailable("runtime returned inconsistent vector dimensions")
        # Ollama's ``dimensions`` is an optional truncation hint; a runtime that
        # ignores it must not be recorded as matching the requested profile.
        if dimensions is not None and len(parsed[0]) != dimensions:
            raise ProviderUnavailable(
                "runtime returned an embedding dimension that does not match the profile"
            )
        return parsed

    async def embed_isolating(
        self,
        model: str,
        inputs: list[str],
        binding: RoleBinding,
        *,
        dimensions: int | None = None,
        truncate: bool | None = None,
    ) -> list[list[float] | None]:
        """Embed one batch, retrying individually when the batch fails.

        Ollama rejects the whole response with HTTP 500 ("unsupported value:
        NaN") when one input produces a non-finite vector; that aborts an entire
        snapshot build. A retried input that still fails returns ``None`` so the
        caller can diagnose that exact chunk instead of losing the document.
        """
        try:
            return list(
                await self.embed(model, inputs, binding, dimensions=dimensions, truncate=truncate)
            )
        except _UnembeddableInput:
            if len(inputs) == 1:
                return [None]
        isolated: list[list[float] | None] = []
        for text in inputs:
            try:
                isolated.append(
                    (
                        await self.embed(
                            model, [text], binding, dimensions=dimensions, truncate=truncate
                        )
                    )[0]
                )
            except _UnembeddableInput:
                isolated.append(None)
        return isolated

    def stream(
        self,
        request: GenerationRequest,
        binding: RoleBinding,
    ) -> AsyncIterator[DraftFragment]:
        return self._stream(request, binding)

    def stream_for_role(
        self,
        request: GenerationRequest,
        binding: RoleBinding,
        role: ModelRole,
    ) -> AsyncIterator[DraftFragment]:
        """Stream under an explicit role (rewriter uses the same runtime/model)."""
        return self._stream(request, binding, role=role)

    async def _stream(
        self,
        request: GenerationRequest,
        binding: RoleBinding,
        *,
        role: ModelRole = ModelRole.GENERATOR,
    ) -> AsyncIterator[DraftFragment]:
        await self._check(binding, role)
        if request.binding_id == "":
            raise ValidationFailed([ErrorDetail(field="binding_id", reason="is required")])
        if request.prompt == "":
            raise ValidationFailed([ErrorDetail(field="prompt", reason="is required")])
        body = {
            "model": binding.identity.exact_tag,
            "prompt": request.prompt,
            "stream": True,
            # Thinking models (qwen3 and relatives) otherwise spend the whole
            # budget in the separate ``thinking`` field and return no draft;
            # grounded generation needs the answer text only.
            "think": False,
            "options": {"num_predict": request.max_tokens},
        }
        if request.response_schema is not None:
            body["format"] = request.response_schema
        if request.temperature is not None:
            body["options"]["temperature"] = request.temperature
        if request.context_tokens is not None:
            body["options"]["num_ctx"] = request.context_tokens
        async for item in self._transport.stream_json(
            f"{self._endpoint(_binding_target(binding))}/api/generate", body
        ):
            if item.get("error"):
                raise ProviderUnavailable("runtime generation failed")
            text = item.get("response")
            if isinstance(text, str) and text:
                yield DraftFragment(text=text)
            if item.get("done") is True:
                return
        raise TransientProviderError("runtime stream ended before completion")

    async def cancel_call(self, handle: TransferHandle) -> CancelResult:
        del handle
        # There is no verified request-level cancellation guarantee here. Closing
        # a client stream is not proof the upstream stopped computation.
        return CancelResult(state="outcome_unknown")

    async def _check(self, binding: RoleBinding, role: ModelRole) -> None:
        if binding.role != role:
            raise ModelCapabilityMissing(role.value)
        if self._guard is None:
            raise InferencePolicyViolation(role.value)
        await self._guard.check(binding)


class OllamaInstaller:
    """Install preview/pull over the same allow-listed endpoint.

    Preview uses ``/api/show`` (read-only). Transfer uses ``/api/pull`` streaming;
    cancellation is only claimed when the adapter confirms it, otherwise the
    outcome stays unknown.
    """

    def __init__(
        self,
        *,
        targets: list[RuntimeTarget],
        endpoints: Mapping[str, str],
        transport: OllamaTransport | None = None,
        runtime: OllamaRuntime | None = None,
    ) -> None:
        self._targets = list(targets)
        self._endpoints = _validate_endpoints(targets, endpoints)
        self._transport = transport or HttpxOllamaTransport()
        self._runtime = runtime

    async def preview(
        self, request: InstallRequest, targets: list[RuntimeTarget], access: AccessScope
    ) -> InstallPreview:
        selected = request.authorize(targets, access)
        if selected.kind != RuntimeKind.OLLAMA or selected.target_id not in self._endpoints:
            raise ModelCapabilityMissing(ModelRole.GENERATOR.value)
        if selected.location != ExecutionLocation.LOCAL:
            raise InferencePolicyViolation(ModelRole.GENERATOR.value)
        try:
            body = await self._transport.post_json(
                f"{self._endpoints[selected.target_id]}/api/show",
                {"name": request.model_ref},
            )
        except _MissingLocalModel:
            # /show only knows installed models. An absent model still needs a
            # read-only preview before the user explicitly confirms a pull.
            body = {}
        license_text = _optional_string(body.get("license"))
        digest = _resolved_digest(body.get("digest"))
        identity_status = "resolved" if digest else "unresolved"
        expected_identity = (
            ModelIdentity(
                model_id=f"{selected.target_id}:{request.model_ref}",
                exact_tag=request.model_ref,
                digest=digest,
                identity_status="resolved",
                runtime_target_id=selected.target_id,
            )
            if digest
            else None
        )
        preview_payload = {
            "target_id": selected.target_id,
            "model_ref": request.model_ref,
            "digest": digest,
            "license": license_text is not None,
        }
        preview_hash = hashlib.sha256(
            json.dumps(preview_payload, sort_keys=True).encode("utf-8")
        ).hexdigest()
        now = utc_now()
        return InstallPreview(
            preview_id=f"preview_{uuid.uuid4().hex}",
            target_id=selected.target_id,
            target_location=selected.location,
            model_ref=request.model_ref,
            preview_hash=preview_hash,
            identity_status=identity_status,
            expected_identity=expected_identity,
            principal_id=access.principal_id,
            expires_at=now + timedelta(minutes=15),
            size_bytes=None,
            missing_layers=None,
            target_cache=None,
            license_url=None,
            unknown_fields=(
                ["size", "missing_layers"]
                + ([] if digest else ["digest"])
                + ([] if license_text else ["license"])
            ),
            created_at=now,
        )

    async def start(
        self,
        plan: InstallPlan,
        preview: InstallPreview,
        confirmation: InstallConfirmation,
        access: AccessScope,
        idempotency_key: str,
        request_hash: str,
    ) -> TransferHandle:
        del idempotency_key, request_hash
        if not access.can_manage_models:
            raise PermissionDenied("model installation")
        if (
            plan.preview_id != preview.preview_id
            or plan.target_id != preview.target_id
            or plan.model_ref != preview.model_ref
        ):
            raise ValidationFailed([ErrorDetail(field="plan", reason="does not match preview")])
        if plan.target_id not in self._endpoints:
            raise ModelCapabilityMissing(ModelRole.GENERATOR.value)
        if preview.principal_id != access.principal_id:
            raise PermissionDenied("model installation")
        if confirmation.confirmed is not True:
            raise ValidationFailed([ErrorDetail(field="confirmed", reason="must be true")])
        if utc_now() >= preview.expires_at:
            raise Conflict(
                "install preview",
                "install preview is expired or belongs to another principal",
            )
        if (
            confirmation.preview_id != preview.preview_id
            or confirmation.preview_hash != preview.preview_hash
        ):
            raise Conflict(
                "install preview",
                "install confirmation does not match the preview",
            )
        observed_identity: ModelIdentity | None = None
        if preview.expected_identity is not None and self._runtime is not None:
            ref = ModelRef(
                model_id=preview.expected_identity.model_id,
                runtime_target_id=preview.target_id,
                exact_tag=preview.expected_identity.exact_tag,
                identity_status=preview.expected_identity.identity_status,
                digest=preview.expected_identity.digest,
            )
            observed = await self._runtime.inspect(ref)
            observed_identity = ModelIdentity(
                model_id=observed.model_id,
                exact_tag=observed.exact_tag,
                digest=observed.digest,
                identity_status=observed.identity_status,
                runtime_target_id=observed.runtime_target_id,
            )
        try:
            preview.assert_confirmable(
                access.principal_id,
                utc_now(),
                confirmation,
                observed_identity=observed_identity,
            )
        except ModelChanged:
            raise
        except ValueError as error:
            raise Conflict("install preview", str(error)) from error
        return TransferHandle(
            handle_id=f"transfer_{uuid.uuid4().hex}",
            target_id=plan.target_id,
            model_ref=plan.model_ref,
        )

    async def follow(self, handle: TransferHandle):
        async for item in self._transport.stream_json(
            f"{self._endpoints[handle.target_id]}/api/pull",
            {"model": handle.model_ref, "stream": True},
        ):
            if item.get("error"):
                raise ProviderUnavailable("runtime model transfer failed")
            status = _optional_string(item.get("status")) or "pulling"
            total = _optional_int(item.get("total"))
            completed = _optional_int(item.get("completed"))
            yield TransferState(
                handle_id=handle.handle_id,
                phase="completed" if status == "success" else "pulling",
                bytes_downloaded=completed,
                total_bytes=total,
            )

    async def cancel(self, handle: TransferHandle) -> CancelResult:
        del handle
        return CancelResult(state="outcome_unknown")

    async def reconcile(self, plan: InstallPlan, handle: TransferHandle | None) -> TransferState:
        """Re-read the runtime catalog to classify an interrupted transfer.

        Ollama exposes no transfer-status endpoint, but a pull that finished
        leaves the model present in ``/api/tags``. Presence is the only
        positive proof available: it means the transfer completed (possibly
        before or after the worker died). Absence proves nothing about partial
        layers, so it stays ``outcome_unknown`` rather than being called failed.
        """
        del plan
        if handle is None:
            return TransferState(handle_id="unknown", phase="unknown", outcome_unknown=True)
        if self._runtime is None:
            return TransferState(handle_id=handle.handle_id, phase="unknown", outcome_unknown=True)
        target = next(
            (
                item
                for item in self._targets
                if item.configured and item.target_id == handle.target_id
            ),
            None,
        )
        if target is None:
            return TransferState(handle_id=handle.handle_id, phase="unknown", outcome_unknown=True)
        match: ModelRef | None = None
        seen: set[str] = set()
        cursor: str | None = None
        try:
            while True:
                page = await self._runtime.list_models(
                    target, ModelQuery(limit=200, cursor=cursor)
                )
                fresh = [item for item in page if item.model_id not in seen]
                if not fresh:
                    break
                match = next(
                    (item for item in fresh if item.exact_tag == handle.model_ref),
                    None,
                )
                if match is not None:
                    break
                seen.update(item.model_id for item in fresh)
                if len(page) < 200:
                    break
                cursor = page[-1].model_id
        except ProviderUnavailable:
            return TransferState(handle_id=handle.handle_id, phase="unknown", outcome_unknown=True)
        if match is None:
            return TransferState(handle_id=handle.handle_id, phase="unknown", outcome_unknown=True)
        return TransferState(
            handle_id=handle.handle_id,
            phase="completed",
            bytes_downloaded=match.size_bytes,
            total_bytes=match.size_bytes,
        )

    async def resume(self, plan: InstallPlan, state: TransferState) -> TransferHandle:
        """Restart an interrupted pull.

        Ollama's pull is content-addressed and skips blobs it already has, so
        re-issuing it continues from the missing layers instead of re-downloading
        completed ones. That is the only continuation the runtime actually
        offers; if the previous attempt already completed, the handle is returned
        without starting a second transfer.
        """
        if plan.target_id not in self._endpoints:
            raise ModelCapabilityMissing(ModelRole.GENERATOR.value)
        if state.phase == "completed" and not state.outcome_unknown:
            return TransferHandle(
                handle_id=f"transfer_{uuid.uuid4().hex}",
                target_id=plan.target_id,
                model_ref=plan.model_ref,
            )
        return TransferHandle(
            handle_id=f"transfer_{uuid.uuid4().hex}",
            target_id=plan.target_id,
            model_ref=plan.model_ref,
        )


def _validate_endpoints(
    targets: list[RuntimeTarget], endpoints: Mapping[str, str]
) -> dict[str, str]:
    by_id = {target.target_id: target for target in targets if target.configured}
    if len(by_id) != sum(target.configured for target in targets):
        raise ValueError("runtime target IDs must be unique")
    if set(endpoints) - set(by_id):
        raise ValueError("endpoints contain a target outside the server allow-list")
    validated: dict[str, str] = {}
    for target_id, raw in endpoints.items():
        target = by_id[target_id]
        if target.kind != RuntimeKind.OLLAMA:
            raise ValueError("Ollama endpoint may only bind an Ollama target")
        parsed = httpx.URL(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.host:
            raise ValueError("runtime endpoint must be an absolute HTTP URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("runtime endpoint cannot contain credentials, query, or fragment")
        if target.location == ExecutionLocation.LOCAL and not _is_loopback_host(parsed.host):
            raise ValueError("local runtime target must use a loopback endpoint")
        validated[target_id] = str(parsed).rstrip("/")
    return validated


def _is_loopback_host(host: str) -> bool:
    import ipaddress

    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _binding_target(binding: RoleBinding) -> str:
    target_id = binding.runtime_target_id
    if target_id is None:
        raise ModelCapabilityMissing(binding.role.value)
    return target_id


def _operation_of(url: httpx.URL) -> str | None:
    """The Ollama API operation this request addresses, ignoring any prefix.

    A server-configured endpoint may legitimately carry a path prefix
    (``http://host/ollama``), so comparing the whole path to ``/api/show``
    silently disabled the error classification: a genuine "model not found"
    became a generic 404 and a NaN embedding became a generic provider error.
    Match the operation suffix instead.
    """
    path = url.path.rstrip("/")
    for operation in ("/api/show", "/api/embed", "/api/generate", "/api/tags", "/api/pull"):
        if path.endswith(operation):
            return operation
    return None


def _response_json(response: httpx.Response) -> Mapping[str, Any]:
    if response.status_code in {404, 500}:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        error = payload.get("error") if isinstance(payload, Mapping) else None
        operation = _operation_of(response.request.url)
        if (
            operation == "/api/show"
            and response.status_code == 404
            and isinstance(error, str)
            and re.fullmatch(r"model ['\"].+['\"] not found(?:, try pulling it first)?", error)
        ):
            raise _MissingLocalModel("unknown", "model is not installed locally")
        if (
            operation == "/api/embed"
            and response.status_code == 500
            and isinstance(error, str)
            and re.fullmatch(r"json: unsupported value: (?:NaN|[+-]?Inf)", error)
        ):
            raise _UnembeddableInput("runtime returned a non-finite vector")
    _raise_status(response)
    try:
        body = response.json()
    except ValueError as exc:
        raise ProviderUnavailable("runtime returned invalid JSON") from exc
    if not isinstance(body, Mapping):
        raise ProviderUnavailable("runtime returned an invalid response")
    return body


def _raise_status(response: httpx.Response) -> None:
    if not response.is_success:
        if response.status_code == 404:
            raise ModelUnavailable("unknown", "runtime endpoint returned not found")
        raise provider_response_error(response, "runtime")


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _optional_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _resolved_digest(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip().lower()
    # Ollama reports ``/api/tags`` digests as bare 64-char hex while other
    # endpoints may prefix ``sha256:``; both identify the same blob.
    if re.fullmatch(r"[0-9a-f]{64}", candidate):
        return f"sha256:{candidate}"
    return candidate if re.fullmatch(r"sha256:[0-9a-f]{64}", candidate) else None


def _float_vector(value: object) -> list[float]:
    if not isinstance(value, list) or not value:
        raise ProviderUnavailable("runtime returned an invalid vector")
    if any(
        isinstance(component, bool) or not isinstance(component, (int, float))
        for component in value
    ):
        raise ProviderUnavailable("runtime returned an invalid vector")
    try:
        result = [float(component) for component in value]
    except (TypeError, ValueError, OverflowError) as exc:
        raise ProviderUnavailable("runtime returned an invalid vector") from exc
    if any(not math.isfinite(component) for component in result):
        raise _UnembeddableInput("runtime returned a non-finite vector")
    return result


__all__ = [
    "HttpxOllamaTransport",
    "InferenceGuard",
    "OllamaDiscovery",
    "OllamaEndpoint",
    "OllamaInstaller",
    "OllamaRuntime",
    "OllamaTransport",
]
