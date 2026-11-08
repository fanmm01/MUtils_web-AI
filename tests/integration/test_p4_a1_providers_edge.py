"""A1 configured provider adapter edges: role and shape failures are explicit."""

from __future__ import annotations

import pytest

from qa_contracts.answers import GenerationRequest
from qa_contracts.errors import (
    FeatureNotImplemented,
    ModelCapabilityMissing,
    ProviderUnavailable,
    ValidationFailed,
)
from qa_contracts.knowledge import Chunk, Locator
from qa_contracts.models import (
    EmbeddingProfile,
    ExecutionLocation,
    InferencePolicy,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_infrastructure.providers import (
    ConfiguredEmbedder,
    ConfiguredGenerator,
    ConfiguredReranker,
    ConfiguredSupportChecker,
    ConfiguredTokenCounter,
    build_provider,
)


def _binding(role: ModelRole = ModelRole.EMBEDDER) -> RoleBinding:
    return RoleBinding(
        role=role,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=ModelIdentity(
            model_id="m:1",
            exact_tag="m:1",
            digest="sha256:" + "a" * 64,
            identity_status="resolved",
            runtime_target_id="t",
        ),
        location=ExecutionLocation.LOCAL,
        runtime_target_id="t",
    )


def _profile() -> EmbeddingProfile:
    identity = _binding().identity
    return EmbeddingProfile(
        profile_key="p",
        model_id=identity.model_id,
        digest=identity.digest,
        identity=identity,
        dimension=2,
        normalized=False,
        preprocessing="none",
        truncation_policy="reject",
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
        prompt="prompt",
    )


class _Runtime:
    """Stand-in runtime: role guards must fire before any provider call."""

    async def embed_isolating(self, model, texts, binding, **kwargs):
        raise AssertionError("must not be called")


def test_embedder_rejects_missing_wiring_and_wrong_roles() -> None:
    profile = _profile()
    with pytest.raises(ValueError, match="batch size"):
        ConfiguredEmbedder(runtime=None, batch_size=0)
    embedder = ConfiguredEmbedder(runtime=None)
    with pytest.raises(FeatureNotImplemented):
        _run(embedder.embed(["x"], profile, _binding()))
    with pytest.raises(FeatureNotImplemented):
        _run(embedder.embed_partial(["x"], None, _binding()))
    wired = ConfiguredEmbedder(runtime=_Runtime())  # type: ignore[arg-type]
    with pytest.raises(ModelCapabilityMissing):
        _run(wired.embed(["x"], profile, _binding(ModelRole.GENERATOR)))
    with pytest.raises(ModelCapabilityMissing):
        _run(wired.embed_partial(["x"], profile, _binding(ModelRole.GENERATOR)))


def test_embedder_offset_diagnostics_and_empty_input() -> None:
    class Runtime:
        async def embed_isolating(self, model, texts, binding, **kwargs):
            return [None if text == "bad" else [1.0, 2.0] for text in texts]

    embedder = ConfiguredEmbedder(runtime=Runtime(), batch_size=2)  # type: ignore[arg-type]
    assert _run(embedder.embed([], _profile(), _binding())) == []
    vectors, failed = _run(
        embedder.embed_partial(["ok", "bad", "ok"], _profile(), _binding())
    )
    assert vectors == [[1.0, 2.0], [1.0, 2.0]]
    assert failed == [1]
    with pytest.raises(ProviderUnavailable, match=r"offset\(s\) \[1\]"):
        _run(embedder.embed(["ok", "bad", "ok"], _profile(), _binding()))


def test_generator_token_counter_and_support_checker_guards() -> None:
    with pytest.raises(FeatureNotImplemented):
        ConfiguredGenerator(runtime=None).stream(_request(), _binding())
    with pytest.raises(ModelCapabilityMissing):
        ConfiguredGenerator(runtime=_Runtime()).stream(  # type: ignore[arg-type]
            _request(), _binding(ModelRole.EMBEDDER)
        )

    counter = ConfiguredTokenCounter(runtime=None)
    with pytest.raises(FeatureNotImplemented):
        _run(counter.count(None, _binding(ModelRole.TOKEN_COUNTER)))
    with pytest.raises(ModelCapabilityMissing):
        _run(counter.count(_request(), _binding(ModelRole.EMBEDDER)))
    with pytest.raises(ValidationFailed):
        _run(
            counter.count(
                _request().model_copy(update={"prompt": ""}),
                _binding(ModelRole.TOKEN_COUNTER),
            )
        )
    assert _run(counter.count(_request(), _binding(ModelRole.TOKEN_COUNTER))) > 0

    checker = ConfiguredSupportChecker(runtime=None)
    with pytest.raises(FeatureNotImplemented):
        _run(checker.check("x", [], None))
    with pytest.raises(ModelCapabilityMissing):
        _run(checker.check("x", [], _binding(ModelRole.EMBEDDER)))
    assert _run(checker.check("  ", [], _binding(ModelRole.SUPPORT_CHECKER))) is False


def test_reranker_and_provider_bundle() -> None:
    class Hit:
        def __init__(self, chunk_id: str, text: str) -> None:
            self.chunk_id = chunk_id
            self.text = text
            self.score = 0.0

        def model_copy(self, update):
            copied = Hit(self.chunk_id, self.text)
            copied.score = update.get("score", self.score)
            return copied

    reranker = ConfiguredReranker(runtime=None)
    with pytest.raises(FeatureNotImplemented):
        _run(reranker.rank("q", [], None))
    with pytest.raises(ModelCapabilityMissing):
        _run(reranker.rank("q", [], _binding(ModelRole.EMBEDDER)))
    ranked = _run(
        reranker.rank(
            "install steps",
            [Hit("a", "unrelated"), Hit("b", "install steps here")],
            _binding(ModelRole.RERANKER),
        )
    )
    assert [hit.chunk_id for hit in ranked] == ["b", "a"]

    bundle = build_provider(None)
    assert bundle.embedder is None and bundle.generator is None


def _unused_chunk() -> Chunk:
    return Chunk(
        chunk_id="c",
        kb_id="kb",
        version_id="v",
        revision_id="r",
        content_hash="h",
        text="t",
        locator=Locator(kind="text_lines", start_line=1, end_line=1),
        ordinal=0,
    )


def _run(awaitable):
    import asyncio

    return asyncio.run(awaitable)
