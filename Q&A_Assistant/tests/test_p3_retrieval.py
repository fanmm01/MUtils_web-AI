from __future__ import annotations

import hashlib

import pytest
from pydantic import ValidationError

from qa_assistant.retrieval import FederatedRetriever, HybridRetriever
from qa_contracts.answers import Hit
from qa_contracts.errors import FeatureNotImplemented, PermissionDenied
from qa_contracts.knowledge import SearchScope
from qa_contracts.models import (
    AccessScope,
    CandidateEmbedder,
    EmbeddingProfile,
    InferenceBinding,
    InferencePolicy,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_contracts.ports import VectorIndexBatch, VectorIndexRow
from qa_contracts.selection import PinnedKBTarget, ResolvedScope
from qa_infrastructure.indexes import DenseIndex, EmbeddingCache

_DIGEST = "sha256:" + "a" * 64


def _profile(profile_key: str, dimension: int) -> EmbeddingProfile:
    identity = ModelIdentity(
        model_id=f"embed-{profile_key}",
        exact_tag=f"embed-{profile_key}:1",
        digest=_DIGEST,
        identity_status="resolved",
        runtime_target_id="local-runtime",
    )
    return EmbeddingProfile(
        profile_key=profile_key,
        model_id=identity.model_id,
        digest=identity.digest,
        dimension=dimension,
        normalized=True,
        preprocessing="nfkc",
        truncation_tokens=128,
        truncation_policy="truncate",
        identity=identity,
    )


def _candidate(kb_id: str, version_id: str, profile: EmbeddingProfile) -> CandidateEmbedder:
    role = RoleBinding(
        role=ModelRole.EMBEDDER,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=profile.identity,
        runtime_target_id="local-runtime",
    )
    return CandidateEmbedder(
        kb_id=kb_id,
        version_id=version_id,
        fingerprint=profile.fingerprint(),
        binding=role,
    )


def _hit(kb_id: str, version_id: str, chunk_id: str, text: str, score: float = 1.0) -> Hit:
    return Hit(
        kb_id=kb_id,
        version_id=version_id,
        revision_id=f"{kb_id}-revision",
        content_hash=f"hash-{chunk_id}",
        chunk_id=chunk_id,
        text=text,
        score=score,
    )


class Keywords:
    def __init__(self, rows: dict[str, list[Hit]] | None = None):
        self.rows = rows or {}

    async def search(self, query, scope, k):
        return self.rows.get(scope.kb_id, [])[:k]


class Embedder:
    def __init__(self):
        self.calls = []

    async def embed(self, texts, profile, binding):
        self.calls.append((tuple(texts), profile.fingerprint(), binding.identity.model_id))
        return [[1.0] + [0.0] * (profile.dimension - 1) for _ in texts]


class VectorReader:
    def __init__(self, rows: dict[str, list[Hit]] | None = None):
        self.rows = rows or {}
        self.calls = []

    async def search(self, vector, scope, k):
        self.calls.append((scope.kb_id, tuple(vector)))
        return self.rows.get(scope.kb_id, [])[:k]


class AuthorizedVectorReader(VectorReader):
    def __init__(self, rows: dict[str, list[Hit]] | None = None):
        super().__init__(rows)
        self.authorized_calls = []

    async def search_authorized(
        self, vector, scope, k, *, resolved_scope, access, evidence_reader
    ):
        self.authorized_calls.append((resolved_scope, access, evidence_reader))
        if evidence_reader is None:
            raise AssertionError("authorized vector reader requires a chunk hydrator")
        ids = [hit.chunk_id for hit in self.rows.get(scope.kb_id, [])[:k]]
        await evidence_reader.load_chunks(ids, resolved_scope, access)
        return self.rows.get(scope.kb_id, [])[:k]


class FakeEvidenceReader:
    def __init__(self, rows: dict[str, list[Hit]]):
        self.rows = rows

    async def load_chunks(self, chunk_ids, scope, access):
        assert all(target.kb_id in access.kb_ids for target in scope.targets)
        by_id = {
            hit.chunk_id: hit
            for hits in self.rows.values()
            for hit in hits
            if hit.chunk_id in chunk_ids
        }
        return list(by_id.values())


class ProfileRecordingVectorReader(AuthorizedVectorReader):
    async def search_authorized(
        self, vector, scope, k, *, resolved_scope, access, evidence_reader
    ):
        self.authorized_calls.append((resolved_scope, access, evidence_reader))
        self.calls.append((scope.kb_id, tuple(vector)))
        if evidence_reader is None:
            raise AssertionError("authorized vector reader requires a chunk hydrator")
        ids = [hit.chunk_id for hit in self.rows.get(scope.kb_id, [])[:k]]
        await evidence_reader.load_chunks(ids, resolved_scope, access)
        return self.rows.get(scope.kb_id, [])[:k]


class Snapshots:
    def __init__(self, scopes: dict[str, SearchScope]):
        self.scopes = scopes

    async def search_scope(self, target, access):
        assert target.kb_id in access.kb_ids
        return self.scopes[target.kb_id]


class Reranker:
    def __init__(self):
        self.calls = []

    async def rank(self, query, hits, binding):
        self.calls.append((query, tuple(hit.chunk_id for hit in hits), binding.role))
        return [
            hit.model_copy(update={"score": float(len(hits) - i)})
            for i, hit in enumerate(hits)
        ]


class TamperingReranker(Reranker):
    async def rank(self, query, hits, binding):
        ranked = await super().rank(query, hits, binding)
        return [ranked[0].model_copy(update={"text": "invented evidence"}), *ranked[1:]]


def _binding(profiles: dict[tuple[str, str], EmbeddingProfile], reranker=None) -> InferenceBinding:
    roles = []
    if reranker:
        identity = ModelIdentity(
            model_id="reranker",
            exact_tag="reranker:1",
            digest=_DIGEST,
            identity_status="resolved",
            runtime_target_id="local-runtime",
        )
        roles.append(
            RoleBinding(
                role=ModelRole.RERANKER,
                policy=InferencePolicy.LOCAL_ONLY,
                identity=identity,
                runtime_target_id="local-runtime",
            )
        )
    return InferenceBinding(
        binding_id="binding",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=roles,
        candidate_embedders=[
            _candidate(kb, version, profile)
            for (kb, version), profile in profiles.items()
        ],
    )


@pytest.mark.asyncio
async def test_federated_retrieval_embeds_per_profile_and_reranks_once() -> None:
    profile_a, profile_b = _profile("a", 2), _profile("b", 3)
    scopes = {
        "kb-a": SearchScope(
            kb_id="kb-a", version_id="v1", keyword_profile="kw", index_ref="kw-a",
            embedding_profile="a", vector_index_ref="vec-a", embedding_fingerprint=profile_a,
        ),
        "kb-b": SearchScope(
            kb_id="kb-b", version_id="v2", keyword_profile="kw", index_ref="kw-b",
            embedding_profile="b", vector_index_ref="vec-b", embedding_fingerprint=profile_b,
        ),
    }
    keywords = Keywords({
        "kb-a": [_hit("kb-a", "v1", "a1", "deploy service steps", 9000.0)],
        "kb-b": [_hit("kb-b", "v2", "b1", "deploy service steps", 0.001)],
    })
    vectors = ProfileRecordingVectorReader({
        "kb-a": [_hit("kb-a", "v1", "a2", "deploy service config")],
        "kb-b": [_hit("kb-b", "v2", "b1", "deploy service steps")],
    })
    embedder, reranker = Embedder(), Reranker()
    hydration_rows = {
        "kb-a": [
            _hit("kb-a", "v1", "a1", "deploy service steps"),
            _hit("kb-a", "v1", "a2", "deploy service config"),
        ],
        "kb-b": [_hit("kb-b", "v2", "b1", "deploy service steps")],
    }
    hybrid = HybridRetriever(
        keyword_reader=keywords,
        vector_reader=vectors,
        embedder=embedder,
        reranker=reranker,
        evidence_reader=FakeEvidenceReader(hydration_rows),
    )
    federated = FederatedRetriever(
        retriever=hybrid, snapshots=Snapshots(scopes), embedder=embedder,
    )
    access = AccessScope(principal_id="principal", kb_ids=["kb-a", "kb-b"])
    binding = _binding({("kb-a", "v1"): profile_a, ("kb-b", "v2"): profile_b}, reranker)
    scope = ResolvedScope(
        scope_id="scope",
        targets=[
            PinnedKBTarget(kb_id="kb-a", version_id="v1"),
            PinnedKBTarget(kb_id="kb-b", version_id="v2"),
        ],
    )

    hits = await federated.retrieve("deploy service", scope, binding, 5, access=access)

    assert len(embedder.calls) == 2
    expected_profiles = {profile_a.fingerprint(), profile_b.fingerprint()}
    assert {item[1] for item in embedder.calls} == expected_profiles
    assert len(reranker.calls) == 1
    assert set(reranker.calls[0][1]) == {"a1", "a2", "b1"}
    assert {hit.chunk_id for hit in hits} == {"a1", "a2", "b1"}
    assert set(vectors.calls) == {
        ("kb-a", (1.0, 0.0)),
        ("kb-b", (1.0, 0.0, 0.0)),
    }


@pytest.mark.asyncio
async def test_federated_retrieval_never_double_reranks_local_candidates() -> None:
    profile = _profile("shared", 2)
    scopes = {
        kb: SearchScope(
            kb_id=kb, version_id="v1", keyword_profile="kw", index_ref=f"kw-{kb}",
            embedding_profile="shared", vector_index_ref=f"vec-{kb}", embedding_fingerprint=profile,
        )
        for kb in ("kb-a", "kb-b")
    }
    reranker, embedder = Reranker(), Embedder()
    vectors = ProfileRecordingVectorReader()
    keyword_rows = {
        kb: [_hit(kb, "v1", f"{kb}-chunk", "deploy service")]
        for kb in scopes
    }
    hybrid = HybridRetriever(
        keyword_reader=Keywords(keyword_rows),
        vector_reader=vectors,
        embedder=embedder,
        reranker=reranker,
        evidence_reader=FakeEvidenceReader(keyword_rows),
    )
    federated = FederatedRetriever(retriever=hybrid, snapshots=Snapshots(scopes))
    access = AccessScope(principal_id="principal", kb_ids=list(scopes))
    binding = _binding({(kb, "v1"): profile for kb in scopes}, reranker)
    scope = ResolvedScope(
        scope_id="scope", targets=[PinnedKBTarget(kb_id=kb, version_id="v1") for kb in scopes]
    )

    await federated.retrieve("deploy service", scope, binding, 5, access=access)

    assert len(reranker.calls) == 1
    assert len(vectors.authorized_calls) == 2
    assert all(call[2] is not None for call in vectors.authorized_calls)


def test_federated_merge_replaces_raw_scores_with_shared_text_coverage() -> None:
    retriever = HybridRetriever(keyword_reader=Keywords())
    federated = FederatedRetriever(
        retriever=retriever,
        snapshots=Snapshots({}),
    )
    rows = {
        "kb-a": [_hit("kb-a", "v1", "a1", "deploy service", score=9999.0)],
        "kb-b": [_hit("kb-b", "v2", "b1", "deploy service steps", score=0.001)],
    }

    merged = federated._merge_all("deploy service", rows)

    assert {hit.score for hit in merged} == {1.0}
    assert all(hit.score not in {9999.0, 0.001} for hit in merged)


def test_merge_score_ignores_question_scaffolding_and_cross_word_bigrams() -> None:
    """A chunk that only echoes the question's phrasing must not outrank one
    that names the thing asked about.

    Regression for 换着问「d100如何掷骰？」: raw Han bigrams yield 如何/何掷 and
    plain coverage weights them exactly like d100, so the chunk that happens to
    contain 「如何…掷骰」 won while the chunk defining d100 lost.
    """
    from qa_assistant.retrieval import _merge_terms

    terms = _merge_terms("d100如何掷骰？")

    assert "d100" in terms
    assert "掷骰" in terms
    assert "如何" not in terms, "question scaffolding carries no topic"
    assert "何掷" not in terms, "a cross-word bigram is not a real token"


def test_merge_score_weights_rare_terms_above_common_ones() -> None:
    """IDF over the merged pool: the rare entity outranks the common verb.

    Mirrors the real corpus distribution behind the reported failure (d100 has
    df 143, 掷骰 has df 460): a chunk naming the entity must beat a chunk that
    only shares the everyday verb. A three-chunk pool cannot express this —
    every term is then equally rare and IDF correctly degenerates to a tie.
    """
    retriever = HybridRetriever(keyword_reader=Keywords())
    federated = FederatedRetriever(retriever=retriever, snapshots=Snapshots({}))
    rows = {
        "kb": [
            _hit("kb", "v1", "echo-1", "如何在战斗中进行掷骰判定"),
            _hit("kb", "v1", "echo-2", "如何决定何时需要掷骰"),
            _hit("kb", "v1", "echo-3", "如何让掷骰更有戏剧性"),
            _hit("kb", "v1", "definition", "百分骰，也就是 d100 的投掷方法"),
            _hit("kb", "v1", "both", "任何 d100 掷骰之前先陈述目标"),
        ]
    }

    merged = federated._merge_all("d100如何掷骰？", rows)

    # Covers both query terms.
    assert merged[0].chunk_id == "both"
    # Covers only the entity — still above every chunk that only echoes the verb.
    assert merged[1].chunk_id == "definition"
    assert {hit.chunk_id for hit in merged[2:]} == {"echo-1", "echo-2", "echo-3"}
    assert merged[1].score > merged[2].score


def test_merge_score_is_comparable_across_knowledge_bases() -> None:
    """The per-KB BM25 scales are discarded; one pooled metric replaces them."""
    retriever = HybridRetriever(keyword_reader=Keywords())
    federated = FederatedRetriever(retriever=retriever, snapshots=Snapshots({}))
    rows = {
        "kb-a": [
            _hit("kb-a", "v1", "a-weak", "部署", score=1e6),
            _hit("kb-a", "v1", "a-strong", "部署 服务 回滚", score=1e-6),
        ],
        "kb-b": [
            _hit("kb-b", "v1", "b-strong", "部署 服务 回滚", score=1e6),
        ],
    }

    merged = federated._merge_all("部署 服务 回滚", rows)

    # The identical chunk bodies in two KBs must score identically.
    by_body: dict[str, set[float]] = {}
    for hit in merged:
        by_body.setdefault(hit.text, set()).add(hit.score)
    assert all(len(scores) == 1 for scores in by_body.values())
    assert merged[0].text == "部署 服务 回滚"


def test_hybrid_fusion_uses_rrf_and_rejects_changed_provenance() -> None:
    retriever = HybridRetriever(keyword_reader=Keywords())
    shared = _hit("kb", "v1", "same", "same text", 99999.0)
    kw = _hit("kb", "v1", "kw", "keyword hit", 1e-9)
    dense = _hit("kb", "v1", "vec", "vector hit", 1e20)
    fused = retriever.fuse([shared, kw], [shared, dense])

    assert fused[0].chunk_id == "same"
    assert fused[0].score == pytest.approx(2 / 61)
    assert fused[0].retrieval_sources == ["keyword", "dense"]
    assert fused[0].channel_ranks == {"keyword": 1, "dense": 1}
    assert {item.chunk_id for item in fused} == {"same", "kw", "vec"}
    with pytest.raises(ValueError, match="immutable chunk provenance"):
        retriever.fuse([shared], [shared.model_copy(update={"revision_id": "other"})])


@pytest.mark.asyncio
async def test_reranker_cannot_rewrite_retrieved_evidence() -> None:
    profile = _profile("rerank", 2)
    hit = _hit("kb-a", "v1", "chunk-a", "authorized source text")
    reranker = TamperingReranker()
    retriever = HybridRetriever(
        keyword_reader=Keywords({"kb-a": [hit]}),
        vector_reader=VectorReader(),
        embedder=Embedder(),
        reranker=reranker,
    )

    with pytest.raises(ValueError, match="changed immutable chunk provenance"):
        await retriever.rerank(
            "source", [hit], _binding({("kb-a", "v1"): profile}, reranker)
        )


@pytest.mark.asyncio
async def test_hybrid_retrieval_builds_query_vector_for_pinned_profile() -> None:
    profile = _profile("query", 2)
    scope = SearchScope(
        kb_id="kb-a", version_id="v1", keyword_profile="kw", index_ref="kw",
        embedding_profile="query", vector_index_ref="vec", embedding_fingerprint=profile,
    )
    embedder, vectors = Embedder(), VectorReader()
    retriever = HybridRetriever(
        keyword_reader=Keywords(), vector_reader=vectors, embedder=embedder
    )

    with pytest.raises(FeatureNotImplemented, match="authorized dense vector reader"):
        await retriever.retrieve(
            "question",
            scope,
            _binding({("kb-a", "v1"): profile}),
            3,
            access=AccessScope(principal_id="principal", kb_ids=["kb-a"]),
            resolved_scope=ResolvedScope(
                scope_id="scope", targets=[PinnedKBTarget(kb_id="kb-a", version_id="v1")]
            ),
        )

    assert embedder.calls == [(('question',), profile.fingerprint(), "embed-query")]
    assert vectors.calls == []


def test_query_vector_rejects_same_dimension_wrong_profile() -> None:
    expected, other = _profile("expected", 2), _profile("other", 2)
    scope = SearchScope(
        kb_id="kb", version_id="v1", keyword_profile="kw", index_ref="kw",
        embedding_profile="expected", vector_index_ref="vec", embedding_fingerprint=expected,
    )
    retriever = HybridRetriever(keyword_reader=Keywords(), embedder=Embedder())

    with pytest.raises(ValueError, match="pinned vector profile"):
        retriever._validate_query_binding(scope, _binding({("kb", "v1"): other}))


@pytest.mark.asyncio
async def test_hybrid_uses_its_own_evidence_reader_for_direct_dense_search() -> None:
    profile = _profile("authorized", 2)
    scope = SearchScope(
        kb_id="kb-a",
        version_id="v1",
        keyword_profile="kw",
        index_ref="kw",
        embedding_profile="authorized",
        vector_index_ref="vec",
        embedding_fingerprint=profile,
    )
    reader = object()
    vectors = AuthorizedVectorReader()
    retriever = HybridRetriever(
        keyword_reader=Keywords(),
        vector_reader=vectors,
        embedder=Embedder(),
        evidence_reader=reader,
    )

    with pytest.raises(FeatureNotImplemented, match="authorized revision evidence reader"):
        await retriever.retrieve(
            "question",
            scope,
            _binding({("kb-a", "v1"): profile}),
            1,
            access=AccessScope(principal_id="principal", kb_ids=["kb-a"]),
            resolved_scope=ResolvedScope(
                scope_id="scope", targets=[PinnedKBTarget(kb_id="kb-a", version_id="v1")]
            ),
        )

    assert vectors.authorized_calls == []


@pytest.mark.asyncio
async def test_federated_scope_never_expands_past_authorized_kbs() -> None:
    scope = ResolvedScope(
        scope_id="scope", targets=[PinnedKBTarget(kb_id="private", version_id="v1")]
    )
    retriever = FederatedRetriever(
        retriever=HybridRetriever(keyword_reader=Keywords()), snapshots=Snapshots({})
    )

    with pytest.raises(PermissionDenied):
        await retriever.retrieve(
            "question", scope,
            InferenceBinding(binding_id="binding", policy=InferencePolicy.LOCAL_ONLY),
            5, access=AccessScope(principal_id="principal", kb_ids=[]),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("persisted", [False, True])
async def test_dense_index_build_is_deterministic_and_rejects_mixed_snapshots(
    tmp_path, persisted
) -> None:
    profile = _profile("dense", 2)
    dense = DenseIndex(tmp_path / "dense" if persisted else None)
    rows = [
        VectorIndexRow(
            kb_id="kb-a", version_id="v1", vector=[1.0, 0.0],
            chunk_id="c1", revision_id="r1", content_hash="h1",
        ),
        VectorIndexRow(
            kb_id="kb-a", version_id="v1", vector=[0.0, 1.0],
            chunk_id="c2", revision_id="r2", content_hash="h2",
        ),
    ]

    from qa_contracts.ports import VectorIndexBatch

    batch = VectorIndexBatch(kb_id="kb-a", version_id="v1", profile=profile, rows=rows)
    ref = await dense.build(batch)
    assert ref == await dense.build(batch)
    with pytest.raises(ValidationError, match="KB and version"):
        VectorIndexBatch(
            kb_id="kb-a", version_id="v1", profile=profile,
            rows=[rows[0], rows[1].model_copy(update={"kb_id": "kb-b"})],
        )
    with pytest.raises(ValidationError, match="one row per chunk revision"):
        VectorIndexBatch(kb_id="kb-a", version_id="v1", profile=profile, rows=[rows[0], rows[0]])


@pytest.mark.asyncio
async def test_dense_cosine_search_returns_only_pinned_row_provenance() -> None:
    profile = _profile("dense", 2)
    dense = DenseIndex()
    rows = [
        VectorIndexRow(
            kb_id="kb-a", version_id="v1", vector=[1.0, 0.0],
            chunk_id="c1", revision_id="r1", content_hash="h1",
        ),
        VectorIndexRow(
            kb_id="kb-a", version_id="v1", vector=[0.0, 1.0],
            chunk_id="c2", revision_id="r2", content_hash="h2",
        ),
    ]
    from qa_contracts.ports import VectorIndexBatch

    ref = await dense.build(
        VectorIndexBatch(kb_id="kb-a", version_id="v1", profile=profile, rows=rows)
    )
    scope = SearchScope(
        kb_id="kb-a", version_id="v1", keyword_profile="kw", index_ref="kw-ref",
        vector_index_ref=ref, embedding_fingerprint=profile,
    )

    hits = dense.cosine_search([0.9, 0.1], scope, 2)

    assert [row[2] for row in hits] == ["c1", "c2"]
    assert [row[3] for row in hits] == ["r1", "r2"]
    assert hits[0][4] > hits[1][4]
    with pytest.raises(ValueError, match="pinned vector snapshot"):
        dense.cosine_search([1.0, 0.0], scope.model_copy(update={"version_id": "v2"}), 1)


@pytest.mark.asyncio
async def test_dense_search_refuses_without_per_request_authorized_reader() -> None:
    profile = _profile("dense", 2)
    dense = DenseIndex()
    row = VectorIndexRow(
        kb_id="kb-a", version_id="v1", vector=[1.0, 0.0], chunk_id="c1",
        revision_id="r1", content_hash="h1",
    )
    ref = await dense.build(
        VectorIndexBatch(kb_id="kb-a", version_id="v1", profile=profile, rows=[row])
    )
    scope = SearchScope(
        kb_id="kb-a", version_id="v1", keyword_profile="kw", index_ref="kw-ref",
        vector_index_ref=ref, embedding_fingerprint=profile,
    )

    with pytest.raises(FeatureNotImplemented, match="per-request authorized chunk evidence port"):
        await dense.search([1.0, 0.0], scope, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("persisted", [False, True])
async def test_embedding_cache_round_trips_and_rejects_invalid_vectors(tmp_path, persisted) -> None:
    cache = EmbeddingCache(tmp_path / "cache" if persisted else None)
    await cache.put_many({"full-profile:text-hash": [0.25, -0.75]})
    reader = EmbeddingCache(tmp_path / "cache") if persisted else cache

    assert await reader.get_many(["missing", "full-profile:text-hash"]) == {
        "full-profile:text-hash": [0.25, -0.75]
    }
    with pytest.raises(ValueError, match="finite non-empty vectors"):
        await cache.put_many({"bad": [float("nan")]})
    with pytest.raises(ValueError, match="keys must be unique"):
        await cache.get_many(["same", "same"])


class ScorePreferringReranker:
    """Rewards a chunk regardless of query words; proves merge() honors rerank."""

    def __init__(self):
        self.calls = []

    async def rank(self, query, hits, binding):
        self.calls.append((query, tuple(hit.chunk_id for hit in hits), binding.role))
        return sorted(
            (hit.model_copy(update={"score": hit.score}) for hit in hits),
            key=lambda hit: (0 if hit.chunk_id == "topical" else 1, hit.chunk_id),
        )


@pytest.mark.asyncio
async def test_federated_merge_applies_one_common_rerank_before_truncation() -> None:
    profile = _profile("merge", 2)
    scopes = {
        kb: SearchScope(
            kb_id=kb, version_id="v1", keyword_profile="kw", index_ref=f"kw-{kb}",
            embedding_profile="merge", vector_index_ref=f"vec-{kb}",
            embedding_fingerprint=profile,
        )
        for kb in ("kb-a", "kb-b")
    }
    # kb-a has a query-word hit; kb-b only a paraphrased but far more relevant one.
    rows = {
        "kb-a": [_hit("kb-a", "v1", "lexical", "deploy service", 999.0)],
        "kb-b": [_hit("kb-b", "v1", "topical", "release procedure", 0.001)],
    }
    reranker = ScorePreferringReranker()
    hybrid = HybridRetriever(
        keyword_reader=Keywords(rows),
        vector_reader=AuthorizedVectorReader(),
        embedder=Embedder(),
        reranker=reranker,
        evidence_reader=FakeEvidenceReader(rows),
    )
    federated = FederatedRetriever(retriever=hybrid, snapshots=Snapshots(scopes))
    binding = _binding({(kb, "v1"): profile for kb in scopes}, reranker)

    merged = await federated.merge(
        "deploy service",
        {"kb-a": rows["kb-a"], "kb-b": rows["kb-b"]},
        1,
        binding,
    )

    assert len(reranker.calls) == 1
    assert set(reranker.calls[0][1]) == {"lexical", "topical"}
    # One rerank ran on the fair candidate set, then the global top-1 was taken.
    assert [hit.chunk_id for hit in merged] == ["topical"]


@pytest.mark.asyncio
async def test_federated_merge_without_reranker_role_stays_lexical_not_semantic() -> None:
    rows = {
        "kb-a": [_hit("kb-a", "v1", "lexical", "deploy service", 999.0)],
        "kb-b": [_hit("kb-b", "v1", "topical", "release procedure", 0.001)],
    }
    hybrid = HybridRetriever(keyword_reader=Keywords(rows))
    federated = FederatedRetriever(retriever=hybrid, snapshots=Snapshots({}))

    merged = await federated.merge(
        "deploy service",
        rows,
        1,
        InferenceBinding(binding_id="keyword-only", policy=InferencePolicy.LOCAL_ONLY),
    )

    assert [hit.chunk_id for hit in merged] == ["lexical"]


@pytest.mark.asyncio
async def test_dense_index_caches_immutable_payload_and_still_revalidates_scope() -> None:
    profile = _profile("cache", 2)
    dense = DenseIndex()
    from qa_contracts.ports import VectorIndexBatch

    digest = hashlib.sha256(b"text").hexdigest()
    ref = await dense.build(VectorIndexBatch(
        kb_id="kb-a", version_id="v1", profile=profile,
        rows=[VectorIndexRow(
            kb_id="kb-a", version_id="v1", vector=[1.0, 0.0],
            chunk_id="c1", revision_id="r1", content_hash=digest,
        )],
    ))
    hydrating = [_hit("kb-a", "v1", "c1", "text").model_copy(
        update={"revision_id": "r1", "content_hash": digest}
    )]
    scope = SearchScope(
        kb_id="kb-a", version_id="v1", keyword_profile="kw", index_ref="kw-ref",
        vector_index_ref=ref, embedding_fingerprint=profile,
    )

    await dense.search_authorized(
        [1.0, 0.0], scope, 1,
        resolved_scope=ResolvedScope(
            scope_id="s", targets=[PinnedKBTarget(kb_id="kb-a", version_id="v1")]
        ),
        access=AccessScope(principal_id="p", kb_ids=["kb-a"]),
        evidence_reader=FakeEvidenceReader({"kb-a": hydrating}),
    )
    assert dense.cache_misses == 1
    await dense.search_authorized(
        [1.0, 0.0], scope, 1,
        resolved_scope=ResolvedScope(
            scope_id="s", targets=[PinnedKBTarget(kb_id="kb-a", version_id="v1")]
        ),
        access=AccessScope(principal_id="p", kb_ids=["kb-a"]),
        evidence_reader=FakeEvidenceReader({"kb-a": hydrating}),
    )
    assert (dense.cache_hits, dense.cache_misses) == (1, 1)

    # Reusing the cache never bypasses per-request authorization or scope pinning.
    with pytest.raises(PermissionDenied):
        await dense.search_authorized(
            [1.0, 0.0], scope, 1,
            resolved_scope=ResolvedScope(
                scope_id="s", targets=[PinnedKBTarget(kb_id="kb-a", version_id="v1")]
            ),
            access=AccessScope(principal_id="p", kb_ids=[]),
            evidence_reader=FakeEvidenceReader({"kb-a": hydrating}),
        )
    with pytest.raises(ValueError, match="single pinned snapshot"):
        await dense.search_authorized(
            [1.0, 0.0], scope, 1,
            resolved_scope=ResolvedScope(
                scope_id="s", targets=[PinnedKBTarget(kb_id="kb-a", version_id="v2")]
            ),
            access=AccessScope(principal_id="p", kb_ids=["kb-a"]),
            evidence_reader=FakeEvidenceReader({"kb-a": hydrating}),
        )


class FetchRecordingKeywords(Keywords):
    def __init__(self, rows):
        super().__init__(rows)
        self.calls = []

    async def search(self, query, scope, k):
        self.calls.append((scope.kb_id, k))
        return await super().search(query, scope, k)


class FetchRecordingVectors(AuthorizedVectorReader):
    def __init__(self, rows):
        super().__init__(rows)
        self.fetch_sizes = []

    async def search_authorized(self, vector, scope, k, **kwargs):
        self.fetch_sizes.append((scope.kb_id, k))
        return await super().search_authorized(vector, scope, k, **kwargs)


class LateEvidenceReranker(Reranker):
    async def rank(self, query, hits, binding):
        self.calls.append((query, tuple(hit.chunk_id for hit in hits), binding.role))
        # Rebuild the DTO as an adapter might; the retriever must restore channel
        # provenance from its input rather than trust the scorer to preserve it.
        scored = [
            Hit.model_validate({
                **hit.model_dump(exclude={"retrieval_sources", "channel_ranks"}),
                "score": 1.0 if hit.chunk_id.endswith("-9") else 0.0,
            })
            for hit in hits
        ]
        return sorted(scored, key=lambda hit: (-hit.score, hit.chunk_id))


@pytest.mark.asyncio
async def test_real_channel_overfetch_keeps_late_evidence_until_one_global_rerank() -> None:
    profiles = {"kb-a": _profile("a", 2), "kb-b": _profile("b", 3)}
    scopes = {
        kb: SearchScope(
            kb_id=kb, version_id="v1", keyword_profile="kw", index_ref=f"kw-{kb}",
            vector_index_ref=f"vec-{kb}", embedding_fingerprint=profile,
        )
        for kb, profile in profiles.items()
    }
    rows = {
        kb: [_hit(kb, "v1", f"{kb}-{index}", "release procedure") for index in range(1, 31)]
        for kb in profiles
    }
    keywords, vectors = FetchRecordingKeywords(rows), FetchRecordingVectors(rows)
    reranker = LateEvidenceReranker()
    hybrid = HybridRetriever(
        keyword_reader=keywords, vector_reader=vectors, embedder=Embedder(),
        evidence_reader=FakeEvidenceReader(rows), reranker=reranker, retrieval_fetch_k=30,
    )
    federated = FederatedRetriever(retriever=hybrid, snapshots=Snapshots(scopes))
    scope = ResolvedScope(
        scope_id="scope", targets=[PinnedKBTarget(kb_id=kb, version_id="v1") for kb in profiles]
    )
    result = await federated.retrieve(
        "deploy service", scope,
        _binding({(kb, "v1"): profile for kb, profile in profiles.items()}, reranker),
        3, access=AccessScope(principal_id="p", kb_ids=list(profiles)),
    )
    assert sorted(keywords.calls) == [("kb-a", 30), ("kb-b", 30)]
    assert sorted(vectors.fetch_sizes) == [("kb-a", 30), ("kb-b", 30)]
    assert len(reranker.calls) == 1 and len(reranker.calls[0][1]) == 60
    assert len(result) == 3
    assert {hit.chunk_id for hit in result[:2]} == {"kb-a-9", "kb-b-9"}
    for hit in result[:2]:
        assert hit.retrieval_sources == ["keyword", "dense"]
        assert hit.channel_ranks == {"keyword": 9, "dense": 9}
        assert hit.content_hash == f"hash-{hit.chunk_id}"


@pytest.mark.asyncio
async def test_direct_hybrid_reranks_expanded_keyword_candidates_before_final_k() -> None:
    rows = {"kb": [_hit("kb", "v1", f"chunk-{index}", "source") for index in range(1, 31)]}
    keywords, reranker = FetchRecordingKeywords(rows), LateEvidenceReranker()
    retriever = HybridRetriever(
        keyword_reader=keywords, reranker=reranker, retrieval_fetch_k=30,
    )
    result = await retriever.retrieve(
        "q", SearchScope(kb_id="kb", version_id="v1", keyword_profile="kw", index_ref="kw"),
        _binding({}, reranker), 3,
    )
    assert keywords.calls == [("kb", 30)]
    assert len(reranker.calls) == 1 and len(reranker.calls[0][1]) == 30
    assert len(result) == 3 and result[0].chunk_id == "chunk-9"
    assert result[0].channel_ranks == {"keyword": 9}


@pytest.mark.parametrize("fetch", [0, 101, -1, True, 1.5])
def test_explicit_fetch_budget_is_bounded(fetch) -> None:
    with pytest.raises(ValueError, match="retrieval_fetch_k"):
        HybridRetriever(keyword_reader=Keywords(), retrieval_fetch_k=fetch)


def test_fetch_budget_respects_larger_final_k_and_keeps_legacy_limits() -> None:
    legacy = HybridRetriever(keyword_reader=Keywords())
    configured = HybridRetriever(keyword_reader=Keywords(), retrieval_fetch_k=30)
    assert legacy.fetch_k(7) == 7
    assert configured.fetch_k(7) == 30
    assert configured.fetch_k(50) == 50
    assert configured.fetch_k(1000) == 100
    with pytest.raises(ValueError, match="positive"):
        configured.fetch_k(0)


def test_expanded_merge_keeps_diverse_sources_and_uses_ranks_not_raw_cosines() -> None:
    retriever = FederatedRetriever(
        retriever=HybridRetriever(keyword_reader=Keywords(), retrieval_fetch_k=30),
        snapshots=Snapshots({}),
    )
    rows = {
        "kb-a": [
            _hit("kb-a", "v1", f"a{rank}", "synonym", 1e9).model_copy(update={
                "retrieval_sources": ["dense"], "channel_ranks": {"dense": rank},
            }) for rank in range(1, 5)
        ],
        "kb-b": [_hit("kb-b", "v1", "b1", "paraphrase", -0.9).model_copy(update={
            "retrieval_sources": ["dense"], "channel_ranks": {"dense": 1},
        })],
    }
    first = retriever._merge_all("deployment", rows)
    second = retriever._merge_all("deployment", dict(reversed(list(rows.items()))))
    assert first == second
    assert {hit.kb_id for hit in first[:2]} == {"kb-a", "kb-b"}
    assert first[0].score == first[1].score
    assert first[1].channel_ranks == {"dense": 1}
    assert first[0].score not in {1e9, -0.9}


@pytest.mark.asyncio
async def test_global_rerank_ties_preserve_expanded_pool_diversity_and_ranks() -> None:
    class EqualReranker:
        async def rank(self, query, hits, binding):
            return [
                hit.model_copy(update={"score": 0.0})
                for hit in sorted(hits, key=lambda hit: hit.chunk_id)
            ]

    reranker = EqualReranker()
    retriever = FederatedRetriever(
        retriever=HybridRetriever(
            keyword_reader=Keywords(), reranker=reranker, retrieval_fetch_k=30,
        ),
        snapshots=Snapshots({}),
    )
    rows = {
        "kb-a": [_hit("kb-a", "v1", f"a{rank}", "release") for rank in range(4)],
        "kb-b": [_hit("kb-b", "v1", "z", "release")],
    }
    result = await retriever.merge("deployment", rows, 2, _binding({}, reranker))
    assert {hit.kb_id for hit in result} == {"kb-a", "kb-b"}
    assert all(hit.score == 0.0 for hit in result)
