"""OpenAI-compatible external model adapter (G1).

The original plan (§3.6/§8.1.16) requires both a local runtime and an
operator-configured external model to be usable. This adapter implements the
*structure* honestly:

* the endpoint is server-configured and allow-listed, never taken from a
  request;
* ``local_only`` bindings are refused before any network call, so a remote
  endpoint can never silently serve a local-only request;
* the API key is read from the process environment at call time, never logged,
  stored or echoed.

No live call is made by the test suite: without an operator-provided endpoint
and credential the capability is reported as blocked rather than assumed.
"""

from __future__ import annotations

import codecs
import json
import math
import os
from collections.abc import AsyncIterator, Mapping
from contextlib import aclosing
from hashlib import sha256
from typing import Any, Literal

import httpx

from qa_contracts.answers import DraftFragment, GenerationRequest
from qa_contracts.errors import (
    InferencePolicyViolation,
    ModelCapabilityMissing,
    ModelChanged,
    ModelUnavailable,
    ProviderUnavailable,
    TransientProviderError,
    ValidationFailed,
)
from qa_contracts.models import (
    EXTERNAL_RUNTIME_ID,
    ExecutionLocation,
    InferencePolicy,
    ModelRef,
    ModelRole,
    RoleBinding,
)

from .provider_failures import provider_response_error, provider_transport_error

_DEFAULT_MAX_RESPONSE_BYTES = 16 * 1024 * 1024


async def _is_upstream_failure(response: httpx.Response) -> bool:
    """Some gateways report their own upstream failures as HTTP 400."""
    if response.status_code != 400:
        return False
    data = bytearray()
    async with aclosing(response.aiter_bytes(chunk_size=4096)) as chunks:
        async for chunk in chunks:
            remaining = 4096 - len(data)
            if remaining <= 0:
                break
            data.extend(chunk[:remaining])
            if len(data) >= 4096:
                break
    try:
        parsed = json.loads(bytes(data))
    except ValueError:
        return False
    error = parsed.get("error") if isinstance(parsed, Mapping) else None
    return isinstance(error, Mapping) and error.get("type") == "upstream_error"


class OpenAICompatibleRuntime:
    """Minimal chat-completions adapter over an operator-configured endpoint."""

    def __init__(
        self,
        *,
        endpoint: str,
        api_key_env: str = "QA_EXTERNAL_MODEL_API_KEY",
        model_tag: str | None = None,
        response_format: Literal["json_schema", "json_object"] = "json_schema",
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
        target_id: str = EXTERNAL_RUNTIME_ID,
        api_prefix: str = "/v1",
        thinking: bool | None = None,
        streaming: bool = True,
        embedding_revisions: Mapping[str, str] | None = None,
        max_response_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        if max_response_bytes < 1:
            raise ValueError("max_response_bytes must be positive")
        parsed = httpx.URL(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.host:
            raise ValueError("external model endpoint must be an absolute HTTP URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError(
                "external model endpoint cannot contain credentials, query, or fragment"
            )
        endpoint = str(parsed).rstrip("/")
        self._endpoint = endpoint.removesuffix("/v1") if api_prefix == "/v1" else endpoint
        self._api_base = (
            self._endpoint if api_prefix and self._endpoint.endswith(api_prefix)
            else self._endpoint + api_prefix
        )
        self.target_id = target_id
        self._thinking = thinking
        self._streaming = streaming
        self._embedding_revisions = dict(embedding_revisions or {})
        self._model_tag = model_tag
        self._response_format = response_format
        self._api_key_env = api_key_env
        self._transport = transport
        self._timeout = timeout
        self._max_response_bytes = max_response_bytes
        self._client: httpx.AsyncClient | None = None

    # -- lifecycle --------------------------------------------------------
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            # SSRF boundary: the endpoint is server-configured, redirects could
            # move it elsewhere, and an ambient HTTP(S)_PROXY could route it
            # through an operator-unknown host. Both are disabled explicitly so
            # a later change cannot silently weaken this.
            self._client = httpx.AsyncClient(
                transport=self._transport,
                timeout=self._timeout,
                follow_redirects=False,
                trust_env=False,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -- guards -----------------------------------------------------------
    @staticmethod
    def _require_remote_allowed(binding: RoleBinding, role: ModelRole) -> None:
        if binding.role != role:
            raise ModelCapabilityMissing(role.value)
        if binding.location != ExecutionLocation.CONFIGURED_REMOTE:
            raise InferencePolicyViolation(role.value)
        if binding.policy == InferencePolicy.LOCAL_ONLY:
            # An external endpoint can never satisfy local_only, regardless of
            # what the caller believes the binding says.
            raise InferencePolicyViolation(role.value)

    def _credential(self) -> str | None:
        value = os.environ.get(self._api_key_env)
        return value.strip() if value and value.strip() else None

    def _headers(self) -> dict[str, str]:
        key = self._credential()
        if key is None:
            raise ProviderUnavailable(
                f"the external model has no credential ({self._api_key_env} is unset)"
            )
        return {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}

    def model_ref(self, tag: str) -> ModelRef:
        if self._model_tag is not None and tag != self._model_tag:
            raise ModelUnavailable(tag, "external model is outside the configured catalog")
        deployment_url = self._endpoint if self.target_id == EXTERNAL_RUNTIME_ID else self._api_base
        deployment = sha256(f"{deployment_url}\0{tag}".encode()).hexdigest()
        return ModelRef(
            model_id=f"{self.target_id}:{deployment}",
            runtime_target_id=self.target_id,
            exact_tag=tag,
            deployment_revision=self._embedding_revisions.get(tag),
        )

    # -- operations -------------------------------------------------------
    async def list_models(self) -> list[str]:
        """Discovery is read-only and requires the operator's credential."""
        response = await self._request("GET", "/models", None)
        try:
            body = response.json()
        except ValueError as exc:
            raise ProviderUnavailable("external runtime returned an invalid model list") from exc
        data = body.get("data") if isinstance(body, Mapping) else None
        if not isinstance(data, list):
            raise ProviderUnavailable("external runtime returned an invalid model list")
        names: list[str] = []
        for entry in data:
            tag = entry.get("id") if isinstance(entry, Mapping) else None
            if isinstance(tag, str) and tag and (self._model_tag is None or tag == self._model_tag):
                names.append(tag)
        return names

    async def stream(
        self, request: GenerationRequest, binding: RoleBinding
    ) -> AsyncIterator[DraftFragment]:
        async for fragment in self.stream_for_role(request, binding, ModelRole.GENERATOR):
            yield fragment

    def _check_identity(self, binding: RoleBinding) -> None:
        configured = self.model_ref(binding.identity.exact_tag)
        if (
            not binding.runtime_target_id
            or binding.identity.runtime_target_id != binding.runtime_target_id
            or binding.runtime_target_id != self.target_id
            or configured.model_id != binding.identity.model_id
            or configured.deployment_revision != binding.identity.deployment_revision
        ):
            raise ModelChanged("configured deployment", "changed deployment")

    async def stream_for_role(
        self, request: GenerationRequest, binding: RoleBinding, role: ModelRole
    ) -> AsyncIterator[DraftFragment]:
        if role not in {ModelRole.GENERATOR, ModelRole.REWRITER}:
            raise ModelCapabilityMissing(role.value)
        self._require_remote_allowed(binding, role)
        self._check_identity(binding)
        if not request.prompt.strip():
            raise ValidationFailed([])
        payload = {
            "model": binding.identity.exact_tag,
            "messages": [
                {"role": "user", "content": request.prompt},
            ],
            "stream": self._streaming,
        }
        if self._thinking is not None:
            payload["thinking"] = {"type": "enabled" if self._thinking else "disabled"}
        if request.max_tokens:
            payload["max_tokens"] = request.max_tokens
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.response_schema is not None:
            if self._response_format == "json_object":
                payload["response_format"] = {"type": "json_object"}
            else:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "grounded_answer", "strict": True,
                        "schema": request.response_schema,
                    },
                }
        try:
            async for fragment in self._stream_response(payload, binding.identity.exact_tag):
                yield fragment
        except httpx.HTTPError as exc:
            raise provider_transport_error(
                exc, "external runtime stream failed or timed out"
            ) from exc

    def _check_content_length(self, response: httpx.Response) -> None:
        raw_length = response.headers.get("content-length")
        if not raw_length:
            return
        try:
            length = int(raw_length.strip())
        except ValueError:
            return
        if length > self._max_response_bytes:
            raise ProviderUnavailable("upstream response exceeded size limit")

    async def _read_bounded(self, response: httpx.Response) -> bytes:
        self._check_content_length(response)
        data = bytearray()
        chunk_size = min(65536, self._max_response_bytes + 1)
        async for chunk in response.aiter_bytes(chunk_size=chunk_size):
            if len(data) + len(chunk) > self._max_response_bytes:
                raise ProviderUnavailable("upstream response exceeded size limit")
            data.extend(chunk)
        return bytes(data)

    async def _iter_bounded_lines(self, response: httpx.Response) -> AsyncIterator[str]:
        self._check_content_length(response)
        total = 0
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        buffer = ""
        chunk_size = min(65536, self._max_response_bytes + 1)
        async for chunk in response.aiter_bytes(chunk_size=chunk_size):
            total += len(chunk)
            if total > self._max_response_bytes:
                raise ProviderUnavailable("upstream response exceeded size limit")
            buffer += decoder.decode(chunk)
            while True:
                nl = buffer.find("\n")
                cr = buffer.find("\r")
                if nl == -1 and cr == -1:
                    break
                if cr != -1 and (nl == -1 or cr < nl):
                    if cr == len(buffer) - 1:
                        break
                    line = buffer[:cr]
                    buffer = buffer[cr + 2 :] if buffer[cr + 1] == "\n" else buffer[cr + 1 :]
                else:
                    line = buffer[:nl]
                    buffer = buffer[nl + 1 :]
                yield line
        buffer += decoder.decode(b"", final=True)
        if buffer:
            for line in buffer.splitlines():
                yield line

    async def _stream_response(self, payload: dict, tag: str) -> AsyncIterator[DraftFragment]:
        async with self._http().stream(
            "POST", f"{self._api_base}/chat/completions",
            headers=self._headers(), json=payload,
        ) as response:
            if response.status_code == 401:
                raise ProviderUnavailable(
                    "the external model rejected the configured credential"
                )
            if response.status_code == 404:
                raise ModelUnavailable(
                    tag, "external runtime does not serve this model"
                )
            if not response.is_success:
                raise provider_response_error(
                    response, "external runtime",
                    upstream_failure=await _is_upstream_failure(response),
                )
            if not payload["stream"] or response.headers.get("content-type", "").startswith(
                "application/json"
            ):
                raw = await self._read_bounded(response)
                try:
                    choice = json.loads(raw)["choices"][0]
                    content = choice["message"].get("content")
                except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
                    raise ProviderUnavailable("invalid external chat response") from exc
                if choice.get("finish_reason") == "length":
                    raise ProviderUnavailable("external chat response exceeded its token limit")
                if isinstance(content, str) and content:
                    yield DraftFragment(text=content)
                return
            finished = False
            async for line in self._iter_bounded_lines(response):
                if not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    return
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError as exc:
                    raise ProviderUnavailable(
                        "external runtime returned an invalid stream chunk"
                    ) from exc
                choices = chunk.get("choices") if isinstance(chunk, Mapping) else None
                if not isinstance(choices, list) or not choices:
                    continue
                if not isinstance(choices[0], Mapping):
                    continue
                finish_reason = choices[0].get("finish_reason")
                if finish_reason == "length":
                    raise ProviderUnavailable("external chat response exceeded its token limit")
                finished |= bool(finish_reason)
                delta = choices[0].get("delta")
                text = delta.get("content") if isinstance(delta, Mapping) else None
                if isinstance(text, str) and text:
                    yield DraftFragment(text=text)
            if not finished:
                raise TransientProviderError("external runtime stream ended before completion")

    async def embed(
        self,
        model: str,
        inputs: list[str],
        binding: RoleBinding,
        *,
        dimensions: int | None = None,
    ) -> list[list[float]]:
        self._require_remote_allowed(binding, ModelRole.EMBEDDER)
        self._check_identity(binding)
        if model != binding.identity.exact_tag:
            raise ModelChanged("bound embedding model", "changed embedding model")
        if not inputs:
            return []
        payload: dict[str, Any] = {"model": model, "input": inputs}
        if dimensions is not None:
            payload["dimensions"] = dimensions
        response = await self._request("POST", "/embeddings", payload)
        try:
            body = response.json()
        except ValueError as exc:
            raise ProviderUnavailable("external runtime returned invalid embeddings JSON") from exc
        data = body.get("data") if isinstance(body, Mapping) else None
        if not isinstance(data, list) or len(data) != len(inputs):
            raise ProviderUnavailable("external runtime returned an invalid embedding response")
        vectors: dict[int, list[float]] = {}
        for entry in data:
            index = entry.get("index") if isinstance(entry, Mapping) else None
            vector = entry.get("embedding") if isinstance(entry, Mapping) else None
            if type(index) is not int or index in vectors or not 0 <= index < len(inputs):
                raise ProviderUnavailable("external runtime returned an invalid embedding index")
            if not isinstance(vector, list) or not vector or any(
                type(value) not in (float, int) for value in vector
            ):
                raise ProviderUnavailable("external runtime returned an invalid vector")
            try:
                parsed = [float(value) for value in vector]
            except OverflowError as exc:
                raise ProviderUnavailable("external runtime returned an invalid vector") from exc
            if not all(math.isfinite(value) for value in parsed):
                raise ProviderUnavailable("external runtime returned a nonfinite vector")
            if dimensions is None:
                dimensions = len(parsed)
            if len(parsed) != dimensions:
                raise ProviderUnavailable("external embedding dimension does not match the profile")
            vectors[index] = parsed
        return [vectors[index] for index in range(len(inputs))]

    async def _request(
        self, method: str, path: str, payload: dict[str, Any] | None
    ) -> httpx.Response:
        client = self._http()
        try:
            async with client.stream(
                method,
                f"{self._api_base}{path}",
                headers=self._headers(),
                json=payload,
            ) as response:
                if response.status_code == 401:
                    raise ProviderUnavailable(
                        "the external model rejected the configured credential"
                    )
                if not response.is_success:
                    raise provider_response_error(response, "external runtime")
                content = await self._read_bounded(response)
                headers = {}
                content_type = response.headers.get("content-type")
                if content_type is not None:
                    headers["content-type"] = content_type
                return httpx.Response(
                    response.status_code,
                    headers=headers,
                    content=content,
                    request=response.request,
                )
        except httpx.HTTPError as exc:
            raise provider_transport_error(exc, "external runtime request failed") from exc


def build_external_runtime(
    *, endpoint: str | None, api_key_env: str = "QA_EXTERNAL_MODEL_API_KEY",
    model_tag: str | None = None,
    response_format: Literal["json_schema", "json_object"] = "json_schema",
) -> OpenAICompatibleRuntime | None:
    """Build the adapter only for an operator-configured endpoint.

    Returning ``None`` is the honest "blocked, no endpoint provided" state; it
    is reported by capabilities rather than treated as a working provider.
    """
    if not endpoint or not endpoint.strip():
        return None
    return OpenAICompatibleRuntime(
        endpoint=endpoint, api_key_env=api_key_env, model_tag=model_tag,
        response_format=response_format,
    )


__all__ = ["OpenAICompatibleRuntime", "build_external_runtime"]
