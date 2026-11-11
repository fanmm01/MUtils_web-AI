"""Configured model role adapters over the Ollama runtime.

Adapters only carry the server-owned runtime and the immutable role binding into
the frozen ports. Policy, allow-list and identity are checked by
``InferenceGuard`` inside ``OllamaRuntime`` before every request.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

from qa_contracts.answers import DraftFragment, GenerationRequest
from qa_contracts.errors import (
    FeatureNotImplemented,
    ModelCapabilityMissing,
    ProviderUnavailable,
    ValidationFailed,
)
from qa_contracts.knowledge import Chunk
from qa_contracts.models import (
    EmbeddingProfile,
    ExecutionLocation,
    ModelRole,
    RoleBinding,
)

from .ollama import OllamaRuntime


def _without_whitespace(text: str) -> str:
    """Casefold and drop every whitespace character for structural comparison."""
    return "".join(text.casefold().split())


class ConfiguredEmbedder:
    """Batch a whole snapshot through one bounded request per slice.

    One HTTP request for twenty thousand chunks exceeds the request timeout and
    leaves a partially built snapshot; the runtime is still called once per
    slice with the same frozen profile, so the resulting vectors are identical.
    """

    def __init__(self, *, runtime: OllamaRuntime, batch_size: int = 32) -> None:
        if batch_size < 1:
            raise ValueError("embedding batch size must be positive")
        self._runtime = runtime
        self._batch_size = batch_size

    async def embed_partial(
        self, texts: list[str], profile: EmbeddingProfile, binding: RoleBinding
    ) -> tuple[list[list[float]], list[int]]:
        """Return vectors plus the offsets the runtime could not embed.

        A local runtime can reject an otherwise valid input with a non-finite
        vector (llama.cpp returns HTTP 500 "unsupported value: NaN"). Dropping
        the whole snapshot for one such chunk would block an entire corpus, so
        the caller may keep the keyword index for that chunk and record a
        diagnostic instead. ``embed`` keeps the strict all-or-nothing contract.
        """
        if self._runtime is None or binding is None or profile is None:
            raise FeatureNotImplemented("configured model embedder")
        if binding.role != ModelRole.EMBEDDER:
            raise ModelCapabilityMissing(ModelRole.EMBEDDER.value)
        vectors: list[list[float]] = []
        failed: list[int] = []
        for start in range(0, len(texts), self._batch_size):
            slice_texts = texts[start : start + self._batch_size]
            batch = await self._runtime.embed_isolating(
                binding.identity.exact_tag,
                slice_texts,
                binding,
                dimensions=profile.dimension,
                truncate=profile.truncation_policy == "truncate",
            )
            for offset, vector in enumerate(batch):
                if vector is None:
                    failed.append(start + offset)
                else:
                    vectors.append(vector)
        return vectors, failed

    async def embed(
        self, texts: list[str], profile: EmbeddingProfile, binding: RoleBinding
    ) -> list[list[float]]:
        if self._runtime is None or binding is None or profile is None:
            raise FeatureNotImplemented("configured model embedder")
        if binding.role != ModelRole.EMBEDDER:
            raise ModelCapabilityMissing(ModelRole.EMBEDDER.value)
        if not texts:
            return []
        vectors, failed = await self.embed_partial(texts, profile, binding)
        if failed:
            # Name the exact chunk instead of failing the document silently.
            raise ProviderUnavailable(
                "runtime could not embed input(s) at offset(s)"
                f" {failed}; the text is unindexable for this embedding model"
            )
        return vectors


class ConfiguredRewriter:
    """Rewriter adapter over the same runtime under the REWRITER role.

    ``ContextBuilder.rewrite_pinned`` requires a REWRITER binding; reusing the
    generator adapter would fail that role check even though it is the same
    model. This adapter only changes which role is validated.
    """

    def __init__(self, *, runtime: OllamaRuntime | None = None) -> None:
        self._runtime = runtime

    def stream(
        self, request: GenerationRequest, binding: RoleBinding
    ) -> AsyncIterator[DraftFragment]:
        if self._runtime is None:
            raise FeatureNotImplemented("configured model rewriter")
        if binding.role != ModelRole.REWRITER:
            raise ModelCapabilityMissing(ModelRole.REWRITER.value)
        return self._stream(request, binding)

    async def _stream(
        self, request: GenerationRequest, binding: RoleBinding
    ) -> AsyncIterator[DraftFragment]:
        raw = []
        async for fragment in self._runtime.stream_for_role(
            request, binding, ModelRole.REWRITER
        ):
            raw.append(fragment.text)
        text = "".join(raw).strip()
        # A rewriter is asked for a bare query; tolerate a model that wraps it
        # in the same JSON envelope generation uses. An explicitly empty field
        # means "no rewrite" and must NOT leave the JSON envelope as the query.
        if text.startswith("{"):
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                candidate = payload.get("query")
                if not isinstance(candidate, str):
                    candidate = payload.get("text")
                text = candidate.strip() if isinstance(candidate, str) else ""
        if text:
            yield DraftFragment(text=text)


class ConfiguredGenerator:
    """Generator that routes each binding to the runtime it names.

    A ``configured_remote`` binding must reach the external adapter; a local
    binding must never. There is deliberately no fallback: if the remote call
    fails, that failure is what the caller receives.
    """

    def __init__(
        self,
        *,
        runtime: OllamaRuntime | None = None,
        external: object | None = None,
    ) -> None:
        self._runtime = runtime
        self._external = external

    def stream(
        self, request: GenerationRequest, binding: RoleBinding
    ) -> AsyncIterator[DraftFragment]:
        if self._runtime is None and self._external is None:
            raise FeatureNotImplemented("configured model generator")
        if binding is None or request is None:
            raise FeatureNotImplemented("configured model generator")
        if binding.role != ModelRole.GENERATOR:
            raise ModelCapabilityMissing(ModelRole.GENERATOR.value)
        if binding.location == ExecutionLocation.CONFIGURED_REMOTE:
            if self._external is None:
                raise ProviderUnavailable(
                    "the binding names a remote model but no external endpoint"
                    " (QA_EXTERNAL_MODEL_ENDPOINT) is configured"
                )
            return self._external.stream(request, binding)  # type: ignore[union-attr]
        if self._runtime is None:
            raise ProviderUnavailable("no local runtime is configured for this binding")
        return self._runtime.stream(request, binding)


class ConfiguredTokenCounter:
    """Deterministic local estimate; no provider call is required for budgeting."""

    def __init__(self, *, runtime: OllamaRuntime | None = None) -> None:
        self._runtime = runtime

    async def count(self, request: GenerationRequest, binding: RoleBinding) -> int:
        if binding is None or request is None:
            raise FeatureNotImplemented("configured token counter")
        if binding.role != ModelRole.TOKEN_COUNTER:
            raise ModelCapabilityMissing(ModelRole.TOKEN_COUNTER.value)
        if not request.prompt:
            raise ValidationFailed()
        # Conservative character-class estimate; actual model tokenizers differ.
        return max(1, (len(request.prompt) + 2) // 3)


class ConfiguredSupportChecker:
    """Structural local support check over cited chunks.

    The contract calls this a support check, not a semantic judge; it verifies
    the sentence is present in at least one cited chunk after whitespace
    normalization. A configured model-backed checker can replace it later.
    """

    def __init__(self, *, runtime: OllamaRuntime | None = None) -> None:
        self._runtime = runtime

    async def check(self, sentence: str, chunks: list[Chunk], binding: RoleBinding) -> bool:
        if binding is None:
            raise FeatureNotImplemented("configured support checker")
        if binding.role != ModelRole.SUPPORT_CHECKER:
            raise ModelCapabilityMissing(ModelRole.SUPPORT_CHECKER.value)
        if not sentence.strip() or not chunks:
            return False
        # Whitespace is presentation, not content: a PDF line break becomes a
        # space in the stored chunk while a copied sentence joins the halves.
        # Collapsing only runs of spaces left "结果 于" != "结果于" and refused
        # correct, verbatim answers. Removing whitespace keeps the check
        # structural (no paraphrase passes) and is exact for CJK text.
        normalized = _without_whitespace(sentence)
        return any(normalized in _without_whitespace(chunk.text) for chunk in chunks)


class ConfiguredReranker:
    """Local lexical reranker; deterministic text scoring, not a cross-encoder."""

    def __init__(self, *, runtime: OllamaRuntime | None = None) -> None:
        self._runtime = runtime

    async def rank(self, query: str, hits: list, binding: RoleBinding) -> list:
        if binding is None:
            raise FeatureNotImplemented("configured reranker")
        if binding.role != ModelRole.RERANKER:
            raise ModelCapabilityMissing(ModelRole.RERANKER.value)
        # Whitespace tokenization scores every Han query as one term, so Chinese
        # reranking was always 0 or 1. Reuse the evidence tokenizer (Han bigrams
        # with question/quantifier noise removed) instead of a second tokenizer.
        from qa_assistant.evidence import EvidenceGuard

        terms = EvidenceGuard._topical_terms(query)
        evidence_terms = [EvidenceGuard._topical_terms(hit.text) for hit in hits]
        if not terms:
            return [hit.model_copy(update={"score": 0.0}) for hit in hits]

        def score(row: set[str]) -> float:
            return len(terms & row) / len(terms)

        return sorted(
            (
                hit.model_copy(update={"score": score(row)})
                for hit, row in zip(hits, evidence_terms, strict=True)
            ),
            key=lambda hit: (-hit.score, hit.chunk_id),
        )


class ProviderBundle:
    def __init__(
        self,
        *,
        embedder: ConfiguredEmbedder | None = None,
        generator: ConfiguredGenerator | None = None,
        token_counter: ConfiguredTokenCounter | None = None,
        check_runner: ConfiguredSupportChecker | None = None,
        rewriter: ConfiguredRewriter | None = None,
        reranker: ConfiguredReranker | None = None,
    ) -> None:
        self.embedder = embedder
        self.generator = generator
        self.token_counter = token_counter
        self.support_checker = check_runner
        self.rewriter = rewriter
        self.reranker = reranker


def build_provider(
    runtime: OllamaRuntime | None, *, external: object | None = None
) -> ProviderBundle:
    """Assemble adapters for the local runtime and, when configured, a remote one.

    ``external`` is built only from server configuration (never a request), so
    a deployment without an external endpoint is a plain BLOCKED state for
    remote bindings: the call raises rather than falling back to the local
    runtime.
    """
    if runtime is None and external is None:
        return ProviderBundle()
    return ProviderBundle(
        embedder=ConfiguredEmbedder(runtime=runtime) if runtime is not None else None,
        generator=ConfiguredGenerator(runtime=runtime, external=external),
        token_counter=ConfiguredTokenCounter(runtime=runtime),
        check_runner=ConfiguredSupportChecker(runtime=runtime),
        rewriter=ConfiguredRewriter(runtime=runtime),
        reranker=ConfiguredReranker(runtime=runtime),
    )
