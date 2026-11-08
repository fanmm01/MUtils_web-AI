from __future__ import annotations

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


def test_hybrid_fusion_uses_rrf_and_rejects_changed_provenance() -> None:
    retriever = HybridRetriever(keyword_reader=Keywords())
    shared = _hit("kb", "v1", "same", "same text", 99999.0)
    kw = _hit("kb", "v1", "kw", "keyword hit", 1e-9)
    dense = _hit("kb", "v1", "vec", "vector hit", 1e20)
    fused = retriever.fuse([shared, kw], [shared, dense])

    assert fused[0].chunk_id == "same"
    assert fused[0].score == pytest.approx(2 / 61)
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
