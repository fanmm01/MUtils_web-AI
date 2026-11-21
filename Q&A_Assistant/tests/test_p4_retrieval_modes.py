"""Service-level retrieval arms (R4): each mode must run exactly that arm.

``auto`` is the historical behaviour. A forced arm is enforced rather than
degraded: the point of an ablation is that keyword never embeds, vector never
touches BM25, and only ``fusion_rerank`` reranks.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from qa_assistant.retrieval import FederatedRetriever, HybridRetriever
from qa_contracts.answers import Hit
from qa_contracts.knowledge import Locator, LocatorKind, SearchScope
from qa_contracts.models import (
    AccessScope,
    CandidateEmbedder,
    EmbeddingProfile,
    ExecutionLocation,
    InferenceBinding,
    InferencePolicy,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_contracts.retrieval_text import CONTEXTUAL_KEYWORD_PROFILE
from qa_contracts.selection import PinnedKBTarget, ResolvedScope

_DIGEST = "sha256:" + "e" * 64


_MODEL_IDENTITY = ModelIdentity(
    model_id="m",
    exact_tag="m",
    digest=_DIGEST,
    identity_status="resolved",
    runtime_target_id="local",
)


def _profile() -> EmbeddingProfile:
    return EmbeddingProfile(
        profile_key="test-v1",
        model_id="m",
        digest=_DIGEST,
        dimension=2,
        normalized=False,
        preprocessing="none",
        truncation_policy="reject",
        truncation_tokens=32,
        identity=_MODEL_IDENTITY,
    )


def _role(role: ModelRole) -> RoleBinding:
    return RoleBinding(
        role=role,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=_MODEL_IDENTITY,
        location=ExecutionLocation.LOCAL,
        runtime_target_id="local",
    )


def _binding(*roles: ModelRole) -> InferenceBinding:
    candidates = []
    if ModelRole.EMBEDDER in roles:
        profile = _profile()
        candidates.append(
            CandidateEmbedder(
                kb_id="kb",
                version_id="v1",
                fingerprint=profile.fingerprint(),
                binding=_role(ModelRole.EMBEDDER),
            )
        )
    return InferenceBinding(
        binding_id="b1",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[_role(role) for role in roles],
        candidate_embedders=candidates,
    )


def _hit(chunk_id: str, text: str) -> Hit:
    return Hit(
        chunk_id=chunk_id,
        kb_id="kb",
        version_id="v1",
        revision_id="r1",
        content_hash="h1",
        text=text,
        score=1.0,
        locator=Locator(kind=LocatorKind.TEXT_LINES, start_line=1, end_line=1),
    )


@dataclass
class Keywords:
    calls: int = 0

    async def search(self, query, scope, k):  # noqa: ANN001, ANN202
        self.calls += 1
        return [_hit("kw", "keyword text")]


@dataclass
class Vectors:
    calls: int = 0

    async def search_authorized(self, vector, scope, k, **kwargs):  # noqa: ANN001, ANN202
        self.calls += 1
        return [_hit("vec", "vector text")]


@dataclass
class Embedder:
    calls: int = 0

    async def embed(self, texts, profile, binding):  # noqa: ANN001, ANN202
        self.calls += 1
        return [[1.0, 0.0] for _ in texts]


@dataclass
class Reranker:
    calls: int = 0

    async def rank(self, query, hits, binding):  # noqa: ANN001, ANN202
        self.calls += 1
        return list(hits)


@dataclass
class Reader:
    calls: int = 0

    async def load_chunks(self, *args, **kwargs):  # noqa: ANN001, ANN202
        self.calls += 1
        return []


def _scope(vector: bool) -> SearchScope:
    return SearchScope(
        kb_id="kb",
        version_id="v1",
        scope_id="scope",
        keyword_profile="zh-bm25-v1",
        index_ref="idx",
        embedding_profile="test-v1" if vector else None,
        vector_index_ref="dense-idx" if vector else None,
        embedding_fingerprint=_profile() if vector else None,
    )


def _retriever(**kwargs):  # noqa: ANN001, ANN003, ANN202
    return HybridRetriever(keyword_reader=kwargs.pop("keywords"), **kwargs)


def _resolved() -> ResolvedScope:
    return ResolvedScope(
        scope_id="scope", targets=[PinnedKBTarget(kb_id="kb", version_id="v1")]
    )


def _access() -> AccessScope:
    return AccessScope(principal_id="p", kb_ids=["kb"])


@pytest.mark.asyncio
async def test_auto_keeps_the_historical_hybrid_behaviour() -> None:
    keywords, vectors = Keywords(), Vectors()
    retriever = _retriever(
        keywords=keywords,
        vector_reader=vectors,
        embedder=Embedder(),
        evidence_reader=Reader(),
    )
    hits = await retriever.retrieve(
        "q",
        _scope(vector=True),
        _binding(ModelRole.EMBEDDER, ModelRole.RERANKER),
        5,
        access=_access(),
        resolved_scope=_resolved(),
    )
    assert keywords.calls == 1 and vectors.calls == 1
    assert {hit.chunk_id for hit in hits} == {"kw", "vec"}


@pytest.mark.asyncio
async def test_keyword_never_embeds_or_reads_vectors() -> None:
    keywords, vectors, embedder = Keywords(), Vectors(), Embedder()
    retriever = _retriever(
        keywords=keywords,
        vector_reader=vectors,
        embedder=embedder,
        evidence_reader=Reader(),
    )
    retriever.set_retrieval_mode("keyword")
    hits = await retriever.retrieve(
        "q", _scope(vector=True), _binding(), 5, access=_access()
    )
    assert [hit.chunk_id for hit in hits] == ["kw"]
    assert vectors.calls == 0 and embedder.calls == 0


@pytest.mark.asyncio
async def test_keyword_works_without_any_embedder() -> None:
    retriever = _retriever(keywords=Keywords())
    retriever.set_retrieval_mode("keyword")
    hits = await retriever.retrieve("q", _scope(vector=True), _binding(), 5)
    assert [hit.chunk_id for hit in hits] == ["kw"]


@pytest.mark.asyncio
async def test_vector_never_searches_keywords() -> None:
    keywords, vectors = Keywords(), Vectors()
    retriever = _retriever(
        keywords=keywords,
        vector_reader=vectors,
        embedder=Embedder(),
        evidence_reader=Reader(),
    )
    retriever.set_retrieval_mode("vector")
    hits = await retriever.retrieve(
        "q",
        _scope(vector=True),
        _binding(ModelRole.EMBEDDER),
        5,
        access=_access(),
        resolved_scope=_resolved(),
    )
    assert [hit.chunk_id for hit in hits] == ["vec"]
    assert keywords.calls == 0


@pytest.mark.asyncio
async def test_vector_without_an_index_is_an_explicit_error() -> None:
    from qa_contracts.errors import ModelCapabilityMissing

    retriever = _retriever(keywords=Keywords())
    retriever.set_retrieval_mode("vector")
    with pytest.raises(ModelCapabilityMissing):
        await retriever.retrieve("q", _scope(vector=False), _binding(), 5)


@pytest.mark.asyncio
async def test_fusion_does_not_rerank_but_fusion_rerank_does() -> None:
    reranker = Reranker()
    retriever = _retriever(
        keywords=Keywords(),
        vector_reader=Vectors(),
        embedder=Embedder(),
        reranker=reranker,
        evidence_reader=Reader(),
    )
    binding = _binding(ModelRole.EMBEDDER, ModelRole.RERANKER)
    retriever.set_retrieval_mode("fusion")
    await retriever.retrieve(
        "q", _scope(vector=True), binding, 5, access=_access(), resolved_scope=_resolved()
    )
    assert reranker.calls == 0
    retriever.set_retrieval_mode("fusion_rerank")
    await retriever.retrieve(
        "q", _scope(vector=True), binding, 5, access=_access(), resolved_scope=_resolved()
    )
    assert reranker.calls == 1


@pytest.mark.asyncio
async def test_fusion_rerank_without_the_role_fails_closed() -> None:
    from qa_contracts.errors import ModelCapabilityMissing

    retriever = _retriever(
        keywords=Keywords(),
        vector_reader=Vectors(),
        embedder=Embedder(),
        evidence_reader=Reader(),
    )
    retriever.set_retrieval_mode("fusion_rerank")
    with pytest.raises(ModelCapabilityMissing):
        await retriever.retrieve(
            "q",
            _scope(vector=True),
            _binding(ModelRole.EMBEDDER),
            5,
            access=_access(),
            resolved_scope=_resolved(),
        )


def test_an_unknown_mode_is_rejected() -> None:
    retriever = _retriever(keywords=Keywords())
    with pytest.raises(ValueError, match="retrieval mode must be one of"):
        retriever.set_retrieval_mode("dense-magic")


@dataclass
class Snapshots:
    scopes: dict[str, SearchScope] = field(default_factory=dict)

    async def search_scope(self, target, access):  # noqa: ANN001, ANN202
        return self.scopes[target.kb_id]


@pytest.mark.asyncio
async def test_contextual_single_snapshot_keeps_dense_passages_in_cosine_order() -> None:
    class RankedVectors:
        async def search_authorized(self, vector, scope, k, **kwargs):
            return [
                _hit("semantic", "Wait until the indicator turns green."),
                _hit("overlap", "Release procedure checklist."),
            ]

    embedder = Embedder()
    inner = _retriever(
        keywords=Keywords(), vector_reader=RankedVectors(), embedder=embedder,
        evidence_reader=Reader(), retrieval_fetch_k=30,
    )
    scope = _scope(vector=True).model_copy(
        update={"keyword_profile": CONTEXTUAL_KEYWORD_PROFILE}
    )
    federated = FederatedRetriever(
        retriever=inner, snapshots=Snapshots({"kb": scope}), embedder=embedder,
    )
    federated.set_retrieval_mode("vector")
    hits = await federated.retrieve(
        "release procedure", _resolved(), _binding(ModelRole.EMBEDDER), 1, access=_access(),
    )
    assert [(hit.chunk_id, hit.channel_ranks) for hit in hits] == [("semantic", {"dense": 1})]


@pytest.mark.asyncio
async def test_federated_keyword_skips_query_vectors() -> None:
    embedder = Embedder()
    inner = _retriever(keywords=Keywords(), vector_reader=Vectors(), embedder=embedder)
    federated = FederatedRetriever(
        retriever=inner, snapshots=Snapshots({"kb": _scope(vector=True)}), embedder=embedder
    )
    federated.set_retrieval_mode("keyword")
    hits = await federated.retrieve(
        "q", _resolved(), _binding(), 5, access=_access(), resolved_scope=_resolved()
    )
    assert [hit.chunk_id for hit in hits] == ["kw"]
    assert embedder.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("fetch_k", [None, 30])
@pytest.mark.parametrize(
    ("mode", "keyword_calls", "dense_calls", "rerank_calls"),
    [("keyword", 1, 0, 0), ("vector", 0, 1, 0), ("fusion", 1, 1, 0),
     ("fusion_rerank", 1, 1, 1)],
)
async def test_forced_arms_keep_channel_boundaries_with_expanded_fetch(
    fetch_k, mode, keyword_calls, dense_calls, rerank_calls,
) -> None:
    keywords, vectors, embedder, reranker = Keywords(), Vectors(), Embedder(), Reranker()
    retriever = HybridRetriever(
        keyword_reader=keywords, vector_reader=vectors, embedder=embedder,
        reranker=reranker, evidence_reader=Reader(), retrieval_fetch_k=fetch_k,
    )
    retriever.set_retrieval_mode(mode)
    result = await retriever.retrieve(
        "q", _scope(vector=True), _binding(ModelRole.EMBEDDER, ModelRole.RERANKER), 1,
        access=_access(), resolved_scope=_resolved(),
    )
    assert len(result) == 1
    assert (keywords.calls, vectors.calls, embedder.calls, reranker.calls) == (
        keyword_calls, dense_calls, dense_calls, rerank_calls,
    )


@pytest.mark.asyncio
async def test_federated_fusion_skips_global_rerank_but_fusion_rerank_applies_it() -> None:
    reranker = Reranker()
    inner = _retriever(
        keywords=Keywords(),
        vector_reader=Vectors(),
        embedder=Embedder(),
        reranker=reranker,
        evidence_reader=Reader(),
    )
    federated = FederatedRetriever(
        retriever=inner,
        snapshots=Snapshots({"kb": _scope(vector=True)}),
        embedder=Embedder(),
    )
    binding = _binding(ModelRole.EMBEDDER, ModelRole.RERANKER)
    federated.set_retrieval_mode("fusion")
    await federated.retrieve(
        "q", _resolved(), binding, 5, access=_access(), resolved_scope=_resolved()
    )
    assert reranker.calls == 0
    federated.set_retrieval_mode("fusion_rerank")
    await federated.retrieve(
        "q", _resolved(), binding, 5, access=_access(), resolved_scope=_resolved()
    )
    assert reranker.calls == 1
