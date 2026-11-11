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

import json
import os
from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx

from qa_contracts.answers import DraftFragment, GenerationRequest
from qa_contracts.errors import (
    InferencePolicyViolation,
    ModelCapabilityMissing,
    ModelUnavailable,
    ProviderUnavailable,
    ValidationFailed,
)
from qa_contracts.models import (
    ExecutionLocation,
    InferencePolicy,
    ModelRole,
    RoleBinding,
)


class OpenAICompatibleRuntime:
    """Minimal chat-completions adapter over an operator-configured endpoint."""

    def __init__(
        self,
        *,
        endpoint: str,
        api_key_env: str = "QA_EXTERNAL_MODEL_API_KEY",
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        if not endpoint.startswith(("http://", "https://")):
            raise ValueError("external model endpoint must be an absolute HTTP URL")
        self._endpoint = endpoint.rstrip("/")
        self._api_key_env = api_key_env
        self._transport = transport
        self._timeout = timeout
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
        headers = {"Content-Type": "application/json"}
        key = self._credential()
        if key is not None:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    # -- operations -------------------------------------------------------
    async def list_models(self) -> list[str]:
        """Discovery is read-only and requires the operator's credential."""
        response = await self._request("GET", "/v1/models", None)
        body = response.json()
        data = body.get("data") if isinstance(body, Mapping) else None
        if not isinstance(data, list):
            raise ProviderUnavailable("external runtime returned an invalid model list")
        names: list[str] = []
        for entry in data:
            if isinstance(entry, Mapping) and isinstance(entry.get("id"), str):
                names.append(str(entry["id"]))
        return names

    async def stream(
        self, request: GenerationRequest, binding: RoleBinding
    ) -> AsyncIterator[DraftFragment]:
        self._require_remote_allowed(binding, ModelRole.GENERATOR)
        if not request.prompt.strip():
            raise ValidationFailed([])
        payload = {
            "model": binding.identity.exact_tag,
            "messages": [
                {"role": "user", "content": request.prompt},
            ],
            "stream": True,
        }
        if request.max_tokens:
            payload["max_tokens"] = request.max_tokens
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.response_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "grounded_answer", "strict": True,
                    "schema": request.response_schema,
                },
            }
        client = self._http()
        async with client.stream(
            "POST", f"{self._endpoint}/v1/chat/completions",
            headers=self._headers(), json=payload,
        ) as response:
            if response.status_code == 401:
                raise ProviderUnavailable(
                    "the external model rejected the configured credential"
                )
            if response.status_code == 404:
                raise ModelUnavailable(
                    binding.identity.exact_tag, "external runtime does not serve this model"
                )
            if response.status_code >= 400:
                raise ProviderUnavailable(
                    f"external runtime returned HTTP {response.status_code}"
                )
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data = line[len("data: "):].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError as exc:
                    raise ProviderUnavailable(
                        "external runtime returned an invalid stream chunk"
                    ) from exc
                choices = chunk.get("choices") if isinstance(chunk, Mapping) else None
                if not isinstance(choices, list) or not choices:
                    continue
                delta = choices[0].get("delta") if isinstance(choices[0], Mapping) else None
                text = delta.get("content") if isinstance(delta, Mapping) else None
                if isinstance(text, str) and text:
                    yield DraftFragment(text=text)

    async def embed(
        self,
        model: str,
        inputs: list[str],
        binding: RoleBinding,
        *,
        dimensions: int | None = None,
    ) -> list[list[float]]:
        self._require_remote_allowed(binding, ModelRole.EMBEDDER)
        payload: dict[str, Any] = {"model": model, "input": inputs}
        if dimensions is not None:
            payload["dimensions"] = dimensions
        response = await self._request("POST", "/v1/embeddings", payload)
        body = response.json()
        data = body.get("data") if isinstance(body, Mapping) else None
        if not isinstance(data, list) or len(data) != len(inputs):
            raise ProviderUnavailable("external runtime returned an invalid embedding response")
        vectors: list[list[float]] = []
        for entry in data:
            vector = entry.get("embedding") if isinstance(entry, Mapping) else None
            if not isinstance(vector, list) or not vector:
                raise ProviderUnavailable("external runtime returned an invalid vector")
            try:
                parsed = [float(value) for value in vector]
            except (TypeError, ValueError) as exc:
                raise ProviderUnavailable(
                    "external runtime returned an invalid vector"
                ) from exc
            if dimensions is not None and len(parsed) != dimensions:
                raise ProviderUnavailable(
                    "external embedding dimension does not match the profile"
                )
            vectors.append(parsed)
        return vectors

    async def _request(
        self, method: str, path: str, payload: dict[str, Any] | None
    ) -> httpx.Response:
        if self._credential() is None and self._api_key_env:
            # A configured deployment with no credential must say so plainly
            # rather than attempt an unauthenticated billable call.
            raise ProviderUnavailable(
                f"the external model has no credential ({self._api_key_env} is unset)"
            )
        client = self._http()
        try:
            response = await client.request(
                method,
                f"{self._endpoint}{path}",
                headers=self._headers(),
                json=payload,
            )
        except httpx.HTTPError as exc:
            raise ProviderUnavailable("external runtime request failed") from exc
        if response.status_code == 401:
            raise ProviderUnavailable("the external model rejected the configured credential")
        if response.status_code >= 400:
            raise ProviderUnavailable(
                f"external runtime returned HTTP {response.status_code}"
            )
        return response


def build_external_runtime(
    *, endpoint: str | None, api_key_env: str = "QA_EXTERNAL_MODEL_API_KEY"
) -> OpenAICompatibleRuntime | None:
    """Build the adapter only for an operator-configured endpoint.

    Returning ``None`` is the honest "blocked, no endpoint provided" state; it
    is reported by capabilities rather than treated as a working provider.
    """
    if not endpoint or not endpoint.strip():
        return None
    return OpenAICompatibleRuntime(endpoint=endpoint, api_key_env=api_key_env)


__all__ = ["OpenAICompatibleRuntime", "build_external_runtime"]
