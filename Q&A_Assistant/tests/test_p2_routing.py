"""P2 keyword routing/retrieval tests with fake pinned snapshots and readers."""

from __future__ import annotations

import pytest

from qa_assistant.retrieval import FederatedRetriever, HybridRetriever
from qa_assistant.routing import KnowledgeRouter
from qa_contracts.answers import Hit
from qa_contracts.base import Page
from qa_contracts.errors import ModelCapabilityMissing, PermissionDenied
from qa_contracts.knowledge import SearchScope
from qa_contracts.models import (
    CandidateEmbedder,
    EmbeddingProfile,
    InferenceBinding,
    InferencePolicy,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_contracts.operations import AccessScope
from qa_contracts.selection import (
    AutoSelection,
    CatalogQuery,
    ExplicitSelection,
    KBDescriptor,
    KBTarget,
    PinnedKBTarget,
    ProbeBudget,
    ProbeResult,
    RankedKB,
    ResolvedScope,
    RoutingContext,
    SelectionStatus,
)


class Catalog:
    def __init__(self):
        self.rows = [
            KBDescriptor(kb_id="product", name="产品", description="产品安装步骤", version_id="v1"),
            KBDescriptor(kb_id="ops", name="运维", description="服务故障 ERR-404", version_id="v2"),
        ]
        self.fail_after = None
        self.delay = 0

    async def list_authorized(self, access, query: CatalogQuery):
        rows = sorted(
            (item for item in self.rows if item.kb_id in access.kb_ids),
            key=lambda item: item.kb_id,
        )
        if query.cursor is not None:
            rows = [item for item in rows if item.kb_id > query.cursor]
        selected = rows[: query.limit]
        next_cursor = selected[-1].kb_id if len(rows) > query.limit else None
        if self.fail_after is not None and query.cursor == self.fail_after:
            raise RuntimeError("catalog page unavailable")
        return Page(items=selected, next_cursor=next_cursor)

    async def get_authorized(self, access, kb_ids):
        available = {item.kb_id: item for item in self.rows if item.kb_id in access.kb_ids}
        if any(kb_id not in available for kb_id in kb_ids):
            raise PermissionDenied("retrieve knowledge base")
        return [available[kb_id] for kb_id in kb_ids]


class Snapshots:
    def __init__(self):
        self.calls = []
        self.version = {"product": "v1", "ops": "v2"}
        self.delay = 0
        self.vector_profiles: dict[str, EmbeddingProfile] = {}

    async def resolve_many(self, targets, access):
        self.calls.append(("resolve", tuple(item.kb_id for item in targets)))
        return ResolvedScope(
            scope_id="scope",
            targets=[
                PinnedKBTarget(
                    kb_id=item.kb_id, version_id=item.version_id or self.version[item.kb_id]
                )
                for item in targets
            ],
        )

    async def search_scope(self, target, access):
        assert target.kb_id in access.kb_ids
        self.calls.append(("search", target.kb_id, target.version_id))
        if self.delay:
            import asyncio

            await asyncio.sleep(self.delay)
        return SearchScope(
            kb_id=target.kb_id,
            version_id=target.version_id,
            keyword_profile="zh",
            index_ref="ref",
            embedding_profile=(
                self.vector_profiles[target.kb_id].profile_key
                if target.kb_id in self.vector_profiles else None
            ),
            vector_index_ref=(
                f"vector-{target.kb_id}" if target.kb_id in self.vector_profiles else None
            ),
            embedding_fingerprint=self.vector_profiles.get(target.kb_id),
        )

    async def load_chunks(self, target, ids, access):
        assert target.kb_id in access.kb_ids
        self.calls.append(("load_chunks", target.kb_id, target.version_id, tuple(ids)))
        return []


class ProbeRecorder:
    def __init__(self):
        self.calls = []
        self.profiles: dict[str, EmbeddingProfile] = {}

    async def semantic_relevance(self, query, hits, binding):
        binding.require_role(ModelRole.RERANKER)
        return 0.8 if hits else 0.0

    async def retrieve(
        self,
        query,
        scope,
        binding,
        k,
        *,
        access=None,
        resolved_scope=None,
        evidence_reader=None,
    ):
        self.calls.append((query, scope, binding, k, access, resolved_scope, evidence_reader))
        if scope.vector_index_ref is not None:
            await evidence_reader.load_chunks(
                ["candidate-chunk"], resolved_scope, access
            )
        return [
            Hit(
                kb_id=scope.kb_id,
                version_id=scope.version_id,
                revision_id=f"{scope.kb_id}-revision",
                chunk_id=f"{scope.kb_id}-chunk",
                content_hash=f"{scope.kb_id}-hash",
                text="安装服务故障 ERR-404 处理方法",
                score=1.0,
            )
        ]


class Keywords:
    def __init__(self):
        self.calls = []
        self.fail = None

    async def search(self, query, scope, k):
        self.calls.append((scope.kb_id, scope.version_id, k))
        if self.fail == scope.kb_id:
            raise RuntimeError("keyword snapshot unavailable")
        return (
            [
                Hit(
                    kb_id=scope.kb_id,
                    version_id=scope.version_id,
                    revision_id=f"{scope.kb_id}-revision",
                    chunk_id=f"{scope.kb_id}-chunk",
                    content_hash=f"{scope.kb_id}-hash",
                    text="安装服务故障 ERR-404 处理方法"
                    if scope.kb_id == "ops"
                    else "产品安装步骤",
                    score=10000 if scope.kb_id == "product" else 0.1,
                )
            ]
            if ("ERR-404" in query and scope.kb_id == "ops")
            or ("安装" in query and scope.kb_id == "product")
            else []
        )


def build():
    snapshots = Snapshots()
    keywords = Keywords()
    hybrid = HybridRetriever(keyword_reader=keywords)
    catalog = Catalog()
    router = KnowledgeRouter(catalog=catalog, snapshots=snapshots, retriever=hybrid)
    federation = FederatedRetriever(retriever=hybrid, snapshots=snapshots)
    access = AccessScope(principal_id="p", kb_ids=["product", "ops"])
    binding = InferenceBinding(binding_id="no-model", policy=InferencePolicy.LOCAL_ONLY)
    return router, federation, snapshots, keywords, access, binding


@pytest.mark.asyncio
async def test_explicit_single_and_multiple_pin_and_probe_no_extra_kb() -> None:
    router, federation, snapshots, keywords, access, binding = build()
    context = RoutingContext()
    selection = ExplicitSelection(targets=[KBTarget(kb_id="product")])
    prepared = await router.prepare("安装", selection, context, access)
    assert prepared.pinned_targets == [PinnedKBTarget(kb_id="product", version_id="v1")]
    result = await router.select("安装", prepared, context, binding)
    assert result.status == SelectionStatus.RESOLVED
    hits = await federation.retrieve(
        "安装", ResolvedScope(scope_id="s", targets=result.targets), binding, 3, access=access
    )
    assert [item.kb_id for item in hits] == ["product"]
    assert keywords.calls == [("product", "v1", 3)]

    prepared = await router.prepare(
        "安装 ERR-404",
        ExplicitSelection(targets=[KBTarget(kb_id="product"), KBTarget(kb_id="ops")]),
        context,
        access,
    )
    result = await router.select("安装 ERR-404", prepared, context, binding)
    hits = await federation.retrieve(
        "安装 ERR-404",
        ResolvedScope(scope_id="s2", targets=result.targets),
        binding,
        2,
        access=access,
    )
    assert {item.kb_id for item in hits} == {"product", "ops"}
    assert [item.kb_id for item in hits][0] == "ops"  # common text coverage, not raw BM25
    assert [item.score for item in hits][0] > [item.score for item in hits][1]
    assert snapshots.calls[-2:] == [("search", "product", "v1"), ("search", "ops", "v2")]
    assert keywords.calls[-2:] == [("product", "v1", 2), ("ops", "v2", 2)]


@pytest.mark.asyncio
async def test_auto_candidate_allowlist_no_match_ambiguity_and_pins() -> None:
    router, _, snapshots, keywords, access, binding = build()
    context = RoutingContext()
    prepared = await router.prepare("ERR-404", AutoSelection(max_kbs=1), RoutingContext(), access)
    assert [item.kb_id for item in prepared.ranked] == ["ops"]
    with pytest.raises(PermissionDenied):
        await router.select(
            "ERR-404", prepared, RoutingContext(user_questions=["different"]), binding
        )
    with pytest.raises(PermissionDenied):
        await router.select("ERR-404", prepared, RoutingContext(), binding)
    prepared = await router.prepare("ERR-404", AutoSelection(max_kbs=1), RoutingContext(), access)
    result = await router.select("ERR-404", prepared, RoutingContext(), binding)
    assert [(item.kb_id, item.version_id) for item in result.targets] == [("ops", "v2")]
    assert keywords.calls == [("ops", "v2", 5)]
    snapshots.version["ops"] = "v3"  # publication after pinning cannot change this turn

    prepared = await router.prepare("无关问题", AutoSelection(), context, access)
    assert (
        await router.select("无关问题", prepared, context, binding)
    ).status == SelectionStatus.NO_MATCH
    prepared = await router.prepare(
        "安装 ERR-404",
        AutoSelection(),
        RoutingContext(user_questions=["ERR-404"]),
        access,
    )
    assert [item.kb_id for item in prepared.ranked] == ["ops", "product"]
    result = await router.select(
        "安装 ERR-404", prepared, RoutingContext(user_questions=["ERR-404"]), binding
    )
    assert result.status == SelectionStatus.NEEDS_CLARIFICATION
    prepared = await router.prepare("安装", AutoSelection(), context, access)
    with pytest.raises(PermissionDenied):
        await router.select("其他", prepared, context, binding)
    prepared = await router.prepare(
        "产品安装步骤 运维服务故障 ERR-404", AutoSelection(max_kbs=1), context, access
    )
    assert (
        await router.select("产品安装步骤 运维服务故障 ERR-404", prepared, context, binding)
    ).status == SelectionStatus.NEEDS_CLARIFICATION
    prepared = await router.prepare(
        "产品安装步骤 运维服务故障 ERR-404", AutoSelection(max_kbs=2), context, access
    )
    assert (
        len(
            (
                await router.select("产品安装步骤 运维服务故障 ERR-404", prepared, context, binding)
            ).targets
        )
        == 2
    )

    with pytest.raises(PermissionDenied):
        await router.prepare(
            "私有", AutoSelection(candidate_kb_ids=["product", "private"]), context, access
        )
    only_product = await router.prepare(
        "ERR-404", AutoSelection(candidate_kb_ids=["product"]), context, access
    )
    assert (
        await router.select("ERR-404", only_product, context, binding)
    ).status == SelectionStatus.NO_MATCH


@pytest.mark.asyncio
async def test_pagination_and_probe_failures_never_become_partial_success() -> None:
    router, federation, _, keywords, access, binding = build()
    catalog = router._catalog
    catalog.rows = [
        KBDescriptor(kb_id=f"kb-{index:03}", name="安装知识库", version_id=f"v{index}")
        for index in range(201)
    ]
    access = access.model_copy(update={"kb_ids": [item.kb_id for item in catalog.rows]})
    catalog.fail_after = "kb-199"
    with pytest.raises(RuntimeError, match="catalog page"):
        await router.prepare("安装", AutoSelection(), RoutingContext(), access)
    catalog.fail_after = None
    catalog.rows = [
        KBDescriptor(kb_id=f"kb-{index:03}", name="安装知识库", version_id=f"v{index}")
        for index in range(52)
    ]
    access = access.model_copy(update={"kb_ids": [item.kb_id for item in catalog.rows]})
    with pytest.raises(ValueError, match="narrow the candidates"):
        await router.prepare("安装", AutoSelection(), RoutingContext(), access)
    catalog.rows = [
        KBDescriptor(kb_id="product", name="产品", description="产品安装步骤", version_id="v1"),
        KBDescriptor(kb_id="ops", name="运维", description="服务故障 ERR-404", version_id="v2"),
    ]
    access = access.model_copy(update={"kb_ids": ["product", "ops"]})

    prepared = await router.prepare(
        "安装 ERR-404",
        ExplicitSelection(targets=[KBTarget(kb_id="product"), KBTarget(kb_id="ops")]),
        RoutingContext(),
        access,
    )
    keywords.fail = "ops"
    with pytest.raises(RuntimeError, match="unavailable"):
        await federation.retrieve(
            "安装 ERR-404",
            ResolvedScope(scope_id="s", targets=prepared.pinned_targets),
            binding,
            4,
            access=access,
        )

    keywords.fail = None
    keywords.calls.clear()
    prepared = await router.prepare(
        "安装 ERR-404",
        ExplicitSelection(targets=[KBTarget(kb_id="product"), KBTarget(kb_id="ops")]),
        RoutingContext(),
        access,
    )
    result = await router.select("安装 ERR-404", prepared, RoutingContext(), binding)
    keywords.fail = "ops"
    with pytest.raises(RuntimeError, match="unavailable"):
        await federation.retrieve(
            "安装 ERR-404",
            ResolvedScope(scope_id="s", targets=result.targets),
            binding,
            4,
            access=access,
        )
    assert [call[0] for call in keywords.calls] == ["product", "ops"]
    with pytest.raises(PermissionDenied):
        await federation.retrieve(
            "安装",
            ResolvedScope(scope_id="s", targets=result.targets),
            binding,
            4,
            access=AccessScope(principal_id="other", kb_ids=["product"]),
        )


@pytest.mark.asyncio
async def test_auto_selection_then_final_retrieval_is_once_per_selected_kb() -> None:
    router, federation, _, keywords, access, binding = build()
    context = RoutingContext()
    prepared = await router.prepare(
        "安装 ERR-404", AutoSelection(max_kbs=2), context, access
    )
    selected = await router.select("安装 ERR-404", prepared, context, binding)
    assert {target.kb_id for target in selected.targets} == {"product", "ops"}

    keywords.calls.clear()
    scope = ResolvedScope(scope_id="final-scope", targets=selected.targets)
    hits = await federation.retrieve("安装 ERR-404", scope, binding, 7, access=access)

    assert {hit.kb_id for hit in hits} == {"product", "ops"}
    assert sorted((kb, version, k) for kb, version, k in keywords.calls) == [
        ("ops", "v2", 7),
        ("product", "v1", 7),
    ]


@pytest.mark.asyncio
async def test_explicit_selection_full_retrieval_is_one_call_per_target() -> None:
    router, _, _, keywords, access, binding = build()
    context = RoutingContext()
    prepared = await router.prepare(
        "安装 ERR-404",
        ExplicitSelection(targets=[KBTarget(kb_id="product"), KBTarget(kb_id="ops")]),
        context,
        access,
    )
    keywords.calls.clear()

    result, candidate_hits = await router.select_with_candidates(
        "安装 ERR-404", prepared, context, binding, full_retrieval_top_k=6
    )

    assert result.status == SelectionStatus.RESOLVED
    assert candidate_hits is not None
    assert set(candidate_hits) == {"product", "ops"}
    assert sorted(keywords.calls) == [("ops", "v2", 6), ("product", "v1", 6)]


@pytest.mark.asyncio
async def test_auto_selection_full_retrieval_is_one_call_per_candidate() -> None:
    router, _, _, keywords, access, binding = build()
    context = RoutingContext()
    prepared = await router.prepare(
        "安装 ERR-404", AutoSelection(max_kbs=2), context, access
    )
    keywords.calls.clear()

    result, candidate_hits = await router.select_with_candidates(
        "安装 ERR-404", prepared, context, binding, full_retrieval_top_k=9
    )

    assert result.status == SelectionStatus.RESOLVED
    assert candidate_hits is not None
    assert set(candidate_hits) == {"product", "ops"}
    assert sorted((kb, version, k) for kb, version, k in keywords.calls) == [
        ("ops", "v2", 9),
        ("product", "v1", 9),
    ]
    assert all(
        any(hit.kb_id == target.kb_id for hit in candidate_hits[target.kb_id])
        for target in result.targets
    )


@pytest.mark.asyncio
async def test_prepared_selection_registry_is_bounded() -> None:
    router, _, _, _, access, binding = build()
    selection = ExplicitSelection(targets=[KBTarget(kb_id="product")])
    prepared = []

    for _ in range(router._MAX_PREPARED + 1):
        prepared.append(await router.prepare("安装", selection, RoutingContext(), access))

    assert len(router._prepared) == router._MAX_PREPARED
    with pytest.raises(PermissionDenied):
        await router.select("安装", prepared[0], RoutingContext(), binding)


@pytest.mark.asyncio
async def test_failed_probe_consumes_prepared_selection_before_retry() -> None:
    router, _, _, keywords, access, binding = build()
    prepared = await router.prepare("ERR-404", AutoSelection(max_kbs=1), RoutingContext(), access)
    keywords.fail = "ops"

    with pytest.raises(RuntimeError, match="unavailable"):
        await router.select("ERR-404", prepared, RoutingContext(), binding)
    with pytest.raises(PermissionDenied):
        await router.select("ERR-404", prepared, RoutingContext(), binding)

    keywords.fail = None
    retried = await router.prepare("ERR-404", AutoSelection(max_kbs=1), RoutingContext(), access)
    assert (await router.select("ERR-404", retried, RoutingContext(), binding)).status == (
        SelectionStatus.RESOLVED
    )


@pytest.mark.asyncio
async def test_auto_probe_uses_authorized_reader_for_vector_pinned_candidate() -> None:
    profile = EmbeddingProfile(
        profile_key="profile-product",
        model_id="embedder",
        digest="sha256:" + "a" * 64,
        dimension=2,
        normalized=True,
        preprocessing="nfkc",
        truncation_tokens=128,
        truncation_policy="truncate",
        identity=ModelIdentity(
            model_id="embedder",
            exact_tag="embedder:1",
            digest="sha256:" + "a" * 64,
            identity_status="resolved",
            runtime_target_id="local",
        ),
    )
    snapshots = Snapshots()
    snapshots.vector_profiles = {"product": profile}
    retriever = ProbeRecorder()
    router = KnowledgeRouter(catalog=Catalog(), snapshots=snapshots, retriever=retriever)
    access = AccessScope(principal_id="p", kb_ids=["product", "ops"])
    scope = ResolvedScope(
        scope_id="pinned-candidates",
        targets=[PinnedKBTarget(kb_id="product", version_id="v1")],
    )
    binding = InferenceBinding(
        binding_id="binding",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[RoleBinding(
            role=ModelRole.RERANKER,
            policy=InferencePolicy.LOCAL_ONLY,
            identity=ModelIdentity(
                model_id="common-reranker",
                exact_tag="common-reranker:1",
                digest="sha256:" + "b" * 64,
                identity_status="resolved",
                runtime_target_id="local",
            ),
            runtime_target_id="local",
        )],
        candidate_embedders=[
            CandidateEmbedder(
                kb_id="product",
                version_id="v1",
                fingerprint=profile.fingerprint(),
                binding=RoleBinding(
                    role=ModelRole.EMBEDDER,
                    policy=InferencePolicy.LOCAL_ONLY,
                    identity=profile.identity,
                    runtime_target_id="local",
                ),
            )
        ],
    )

    outcomes = await router.probe(
        "安装", scope, ProbeBudget(max_kbs=1), binding, access=access
    )

    assert outcomes[0].has_evidence
    assert snapshots.calls[-1] == (
        "load_chunks", "product", "v1", ("candidate-chunk",)
    )
    assert retriever.calls[0][4] == access
    assert retriever.calls[0][5].targets == scope.targets


@pytest.mark.asyncio
async def test_probe_timeout_aborts_instead_of_reporting_no_match() -> None:
    import asyncio

    router, _, snapshots, _, access, binding = build()
    snapshots.delay = 0.05
    scope = ResolvedScope(
        scope_id="s",
        targets=[PinnedKBTarget(kb_id="product", version_id="v1")],
    )
    with pytest.raises(TimeoutError):
        await router.probe(
            "安装", scope, ProbeBudget(max_kbs=1, timeout_ms=1), binding, access=access
        )
    assert asyncio.get_running_loop().is_running()


@pytest.mark.asyncio
async def test_auto_probe_passes_server_access_and_single_target_scope() -> None:
    snapshots = Snapshots()
    retriever = ProbeRecorder()
    router = KnowledgeRouter(catalog=Catalog(), snapshots=snapshots, retriever=retriever)
    access = AccessScope(principal_id="p", kb_ids=["product", "ops"])
    scope = ResolvedScope(
        scope_id="prepared-scope",
        targets=[PinnedKBTarget(kb_id="product", version_id="v1")],
    )

    await router.probe(
        "安装", scope, ProbeBudget(max_kbs=1), InferenceBinding(
            binding_id="no-model", policy=InferencePolicy.LOCAL_ONLY
        ), access=access
    )

    assert len(retriever.calls) == 1
    query, search_scope, _, k, passed_access, pinned_scope, reader = retriever.calls[0]
    assert (query, search_scope.kb_id, search_scope.version_id, k) == (
        "安装", "product", "v1", 5
    )
    assert passed_access == access
    assert pinned_scope.scope_id == scope.scope_id
    assert pinned_scope.targets == scope.targets
    assert reader._scope == pinned_scope


@pytest.mark.asyncio
async def test_select_and_retrieve_merges_per_kb_hits_with_one_text_metric() -> None:
    """Concatenating per-KB lists leaked KB order and broke the global top_k."""
    from qa_assistant.service import QAService

    router, retriever, _, keywords, access, binding = build()
    context = RoutingContext()
    prepared = await router.prepare(
        "安装 ERR-404", AutoSelection(max_kbs=2), context, access
    )
    merged_calls: list[tuple[str, int, dict[str, list]]] = []

    async def merge(query, per_kb, k, binding):  # type: ignore[no-untyped-def]
        merged_calls.append((query, k, per_kb))
        # One comparable text score across KBs; global truncation applies.
        ordered = sorted(
            (hit for hits in per_kb.values() for hit in hits),
            key=lambda hit: (-hit.score, hit.kb_id, hit.chunk_id),
        )
        return ordered[:k]

    retriever.merge = merge
    service = QAService(
        router=router,
        retriever=retriever,
        context_builder=object(),
        evidence_guard=object(),
        generator=object(),
    )
    result, selected = await service.select_and_retrieve(
        "安装 ERR-404", prepared, context, binding, access, top_k=3
    )

    assert result.status == SelectionStatus.RESOLVED
    assert selected is not None
    assert len(merged_calls) == 1
    query, k, per_kb = merged_calls[0]
    assert query == "安装 ERR-404"
    assert k == 3
    assert set(per_kb) == {"product", "ops"}
    assert len(selected.hits) <= 3
    # Each KB is still retrieved exactly once for the final scope.
    assert sorted((kb, version, top) for kb, version, top in keywords.calls) == [
        ("ops", "v2", 3),
        ("product", "v1", 3),
    ]


def _common_reranker_binding() -> InferenceBinding:
    return InferenceBinding(
        binding_id="common-scoring",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[RoleBinding(
            role=ModelRole.RERANKER,
            policy=InferencePolicy.LOCAL_ONLY,
            identity=ModelIdentity(
                model_id="common-reranker", exact_tag="common-reranker:1",
                digest="sha256:" + "c" * 64, identity_status="resolved",
                runtime_target_id="local",
            ),
            runtime_target_id="local",
        )],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["安装说明", "装配指导"])
async def test_vector_auto_needs_common_scorer_regardless_of_word_overlap(text) -> None:
    snapshots = Snapshots()
    snapshots.vector_profiles = {"product": EmbeddingProfile(
        profile_key="product", model_id="embedder", digest="sha256:" + "a" * 64,
        dimension=2, identity=ModelIdentity(
            model_id="embedder", exact_tag="embedder:1",
            digest="sha256:" + "a" * 64, identity_status="resolved",
            runtime_target_id="local",
        ),
    )}
    class SemanticProbe(ProbeRecorder):
        async def retrieve(self, query, scope, binding, k, **kwargs):
            self.calls.append((scope.kb_id, scope.version_id))
            return [Hit(
                kb_id=scope.kb_id, version_id=scope.version_id,
                revision_id="revision", chunk_id="chunk", content_hash="hash",
                text=text, score=0.8,
            )]
    retriever = SemanticProbe()
    router = KnowledgeRouter(catalog=Catalog(), snapshots=snapshots, retriever=retriever)
    access = AccessScope(principal_id="p", kb_ids=["product"] )
    prepared = await router.prepare(
        "安装", AutoSelection(max_kbs=1), RoutingContext(), access
    )
    with pytest.raises(ModelCapabilityMissing, match="reranker"):
        await router.select_with_candidates(
            "安装", prepared, RoutingContext(),
            InferenceBinding(binding_id="no-scorer", policy=InferencePolicy.LOCAL_ONLY),
            full_retrieval_top_k=3,
        )
    assert retriever.calls == [("product", "v1")]


@pytest.mark.asyncio
async def test_vector_auto_accepts_bound_semantic_paraphrase_and_empty_metadata() -> None:
    snapshots = Snapshots()
    snapshots.vector_profiles = {"product": EmbeddingProfile(
        profile_key="product", model_id="embedder", digest="sha256:" + "a" * 64,
        dimension=2, identity=ModelIdentity(
            model_id="embedder", exact_tag="embedder:1",
            digest="sha256:" + "a" * 64, identity_status="resolved",
            runtime_target_id="local",
        ),
    )}
    catalog = Catalog()
    catalog.rows = [KBDescriptor(
        kb_id="product", name="无关名称", description="", version_id="v1",
    )]
    class SemanticProbe(ProbeRecorder):
        async def retrieve(self, query, scope, binding, k, **kwargs):
            self.calls.append((scope.kb_id, scope.version_id))
            return [Hit(
                kb_id=scope.kb_id, version_id=scope.version_id,
                revision_id="revision", chunk_id="chunk", content_hash="hash",
                text="装配指导", score=0.001,
            )]
    retriever = SemanticProbe()
    router = KnowledgeRouter(catalog=catalog, snapshots=snapshots, retriever=retriever)
    access = AccessScope(principal_id="p", kb_ids=["product"])
    prepared = await router.prepare(
        "安装", AutoSelection(max_kbs=1), RoutingContext(), access
    )
    assert [row.reason for row in prepared.ranked] == ["bounded catalog fallback"]
    result, hits = await router.select_with_candidates(
        "安装", prepared, RoutingContext(), _common_reranker_binding(),
        full_retrieval_top_k=3,
    )
    assert result.status == SelectionStatus.RESOLVED
    assert hits is not None and hits["product"][0].text == "装配指导"
    assert retriever.calls == [("product", "v1")]


@pytest.mark.asyncio
async def test_keyword_only_probe_remains_model_free() -> None:
    router, _, _, _, access, binding = build()
    prepared = await router.prepare(
        "安装", AutoSelection(max_kbs=1), RoutingContext(), access
    )
    result, _ = await router.select_with_candidates(
        "安装", prepared, RoutingContext(), binding, full_retrieval_top_k=3
    )
    assert result.status == SelectionStatus.RESOLVED


class ExpandedCandidates:
    retrieval_mode = "auto"

    def __init__(self):
        self.calls = []

    def fetch_k(self, k):
        return max(k, 30)

    async def semantic_relevance(self, *args):
        raise AssertionError("expanded routing must leave reranking to the global merge")

    async def retrieve(self, query, scope, binding, k, **kwargs):
        self.calls.append((scope.kb_id, k, kwargs))
        return [Hit(
            kb_id=scope.kb_id, version_id=scope.version_id,
            revision_id="revision", chunk_id=f"{scope.kb_id}-{index}", content_hash="hash",
            text="setup guidance" if scope.kb_id == "ops" else "安装说明", score=0.1,
            retrieval_sources=["dense"], channel_ranks={"dense": index},
        ) for index in range(1, k + 1)]


@pytest.mark.asyncio
async def test_broadened_routing_keeps_nonmatching_metadata_and_zero_overlap_candidates() -> None:
    catalog, snapshots, retriever = Catalog(), Snapshots(), ExpandedCandidates()
    router = KnowledgeRouter(
        catalog=catalog, snapshots=snapshots, retriever=retriever, broaden_candidates=True,
    )
    access = AccessScope(principal_id="p", kb_ids=["ops", "product"])
    binding = InferenceBinding(binding_id="keyword", policy=InferencePolicy.LOCAL_ONLY)
    prepared = await router.prepare("安装", AutoSelection(), RoutingContext(), access)
    assert {row.kb_id for row in prepared.ranked} == {"product", "ops"}
    assert next(row.score for row in prepared.ranked if row.kb_id == "ops") == 0.0
    result, candidates = await router.select_with_candidates(
        "安装", prepared, RoutingContext(), binding, full_retrieval_top_k=3,
    )
    assert result.status == SelectionStatus.RESOLVED
    assert {row.kb_id for row in result.targets} == {"product", "ops"}
    assert candidates is not None and all(len(hits) == 30 for hits in candidates.values())
    assert sorted((kb, k) for kb, k, _ in retriever.calls) == [("ops", 30), ("product", 30)]
    for kb, _, kwargs in retriever.calls:
        assert kwargs["rerank"] is False
        assert kwargs["access"] == access
        assert [target.kb_id for target in kwargs["resolved_scope"].targets] == [kb]

    # A client-supplied maximum is a hard cap, even when both KBs have evidence.
    retriever.calls.clear()
    prepared = await router.prepare(
        "安装", AutoSelection(max_kbs=1), RoutingContext(), access,
    )
    result, _ = await router.select_with_candidates(
        "安装", prepared, RoutingContext(), binding, full_retrieval_top_k=3,
    )
    assert [row.kb_id for row in result.targets] == ["product"]
    assert len(retriever.calls) == 2

    # Restricting candidates never expands to the rest of the authorized catalog.
    prepared = await router.prepare(
        "安装", AutoSelection(candidate_kb_ids=["ops"]), RoutingContext(), access,
    )
    result, _ = await router.select_with_candidates(
        "安装", prepared, RoutingContext(), binding, full_retrieval_top_k=3,
    )
    assert [row.kb_id for row in result.targets] == ["ops"]
    with pytest.raises(PermissionDenied):
        await router.prepare(
            "安装", AutoSelection(candidate_kb_ids=["private"]), RoutingContext(), access,
        )


def test_broadened_decision_keeps_true_zero_scores_ties_and_hard_maximum() -> None:
    router = KnowledgeRouter(
        catalog=Catalog(), snapshots=Snapshots(), retriever=object(), broaden_candidates=True,
    )
    ranked = [RankedKB(kb_id=kb, score=0.0) for kb in ("b", "a", "empty")]
    probes = [
        ProbeResult(kb_id=kb, version_id="v1", has_evidence=kb != "empty", score=0.0)
        for kb in ("b", "a", "empty")
    ]
    result = router.decide(ranked, probes, 2)
    assert result.status == SelectionStatus.RESOLVED
    assert [row.kb_id for row in result.targets] == ["a", "b"]
    assert [row.score for row in probes] == [0.0, 0.0, 0.0]
    assert len(router.decide(ranked, probes, 1).targets) == 1
    assert router.decide([], [], 2).status == SelectionStatus.NO_MATCH


@pytest.mark.asyncio
async def test_broadened_catalog_is_deterministic_and_bounded_before_snapshot_reads() -> None:
    catalog, snapshots, retriever = Catalog(), Snapshots(), ExpandedCandidates()
    catalog.rows = [
        KBDescriptor(kb_id=f"kb-{index:03}", name="misc", version_id=f"v{index}")
        for index in reversed(range(65))
    ]
    access = AccessScope(principal_id="p", kb_ids=[row.kb_id for row in catalog.rows])
    router = KnowledgeRouter(
        catalog=catalog, snapshots=snapshots, retriever=retriever,
        broaden_candidates=True, candidate_kb_cap=50,
    )
    first = await router.prepare("setup", AutoSelection(), RoutingContext(), access)
    assert len(first.candidates) == len(first.pinned_targets) == len(first.ranked) == 50
    assert [row.kb_id for row in first.pinned_targets] == [f"kb-{i:03}" for i in range(50)]
    catalog.rows.reverse()
    second = await router.prepare("setup", AutoSelection(), RoutingContext(), access)
    assert first.pinned_targets == second.pinned_targets
    result, _ = await router.select_with_candidates(
        "setup", second, RoutingContext(),
        InferenceBinding(binding_id="keyword", policy=InferencePolicy.LOCAL_ONLY),
        full_retrieval_top_k=3,
    )
    assert len(result.targets) == 20
    assert len(retriever.calls) == 50
    assert all(call[0] in access.kb_ids for call in retriever.calls)


@pytest.mark.parametrize("cap", [0, 51, True])
def test_broadened_catalog_cap_is_bounded(cap) -> None:
    with pytest.raises(ValueError, match="candidate_kb_cap"):
        KnowledgeRouter(
            catalog=Catalog(), snapshots=Snapshots(), retriever=object(),
            broaden_candidates=True, candidate_kb_cap=cap,
        )
