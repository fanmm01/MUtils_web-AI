"""Configured model role adapters over the Ollama runtime.

Adapters only carry the server-owned runtime and the immutable role binding into
the frozen ports. Policy, allow-list and identity are checked by
``InferenceGuard`` inside ``OllamaRuntime`` before every request.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from qa_contracts.answers import DraftFragment, GenerationRequest
from qa_contracts.errors import (
    FeatureNotImplemented,
    ModelCapabilityMissing,
    ProviderUnavailable,
    ValidationFailed,
)
from qa_contracts.knowledge import Chunk
from qa_contracts.models import EmbeddingProfile, ModelRole, RoleBinding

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


class ConfiguredGenerator:
    def __init__(self, *, runtime: OllamaRuntime) -> None:
        self._runtime = runtime

    def stream(
        self, request: GenerationRequest, binding: RoleBinding
    ) -> AsyncIterator[DraftFragment]:
        if self._runtime is None or binding is None or request is None:
            raise FeatureNotImplemented("configured model generator")
        if binding.role != ModelRole.GENERATOR:
            raise ModelCapabilityMissing(ModelRole.GENERATOR.value)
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
        terms = {term for term in query.casefold().split() if term}

        def score(hit) -> float:
            text = hit.text.casefold()
            return len({term for term in terms if term in text}) / max(len(terms), 1)

        return sorted(
            (hit.model_copy(update={"score": score(hit)}) for hit in hits),
            key=lambda hit: (-hit.score, hit.chunk_id),
        )


class ProviderBundle:
    def __init__(
        self,
        *,
        embedder: ConfiguredEmbedder | None = None,
        generator: ConfiguredGenerator | None = None,
        token_counter: ConfiguredTokenCounter | None = None,
        support_checker: ConfiguredSupportChecker | None = None,
        reranker: ConfiguredReranker | None = None,
    ) -> None:
        self.embedder = embedder
        self.generator = generator
        self.token_counter = token_counter
        self.support_checker = support_checker
        self.reranker = reranker


def build_provider(runtime: OllamaRuntime | None) -> ProviderBundle:
    """Assemble adapters only when a server-configured runtime exists."""
    if runtime is None:
        return ProviderBundle()
    return ProviderBundle(
        embedder=ConfiguredEmbedder(runtime=runtime),
        generator=ConfiguredGenerator(runtime=runtime),
        token_counter=ConfiguredTokenCounter(runtime=runtime),
        support_checker=ConfiguredSupportChecker(runtime=runtime),
        reranker=ConfiguredReranker(runtime=runtime),
    )
