"""C1 interface: an optional rewritten retrieval query, default behaviour intact."""

from __future__ import annotations

import inspect

import pytest

from qa_assistant.service import QAService
from qa_contracts.answers import Hit, PinnedRequestContext
from qa_contracts.errors import PermissionDenied, ValidationFailed
from qa_contracts.models import InferenceBinding, InferencePolicy
from qa_contracts.operations import AccessScope
from qa_contracts.selection import (
    AutoSelection,
    PinnedKBTarget,
    PreparedSelection,
    RankedKB,
    SelectionResult,
    SelectionStatus,
)


class Retriever:
    def __init__(self) -> None:
        self.queries: list[str] = []
        self.merges: list[str] = []

    async def retrieve(self, query, scope, binding, k, **kwargs):
        self.queries.append(query)
        return [Hit(
            kb_id=scope.targets[0].kb_id, version_id=scope.targets[0].version_id,
            revision_id="rev", chunk_id="chunk", content_hash="hash",
            text="evidence", score=1.0,
        )]

    async def merge(self, query, per_kb, k, binding):
        self.merges.append(query)
        return [hit for hits in per_kb.values() for hit in hits][:k]

    def deduplicate(self, hits):
        return hits


class Router:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def select_with_candidates(
        self, query, prepared, context, binding, *, full_retrieval_top_k=None,
        retrieval_query=None,
    ):
        self.calls.append((query, retrieval_query, full_retrieval_top_k))
        result = SelectionResult(
            status=SelectionStatus.RESOLVED,
            mode="explicit",
            targets=[PinnedKBTarget(kb_id="kb", version_id="v1")],
        )
        return result, {"kb": []}


def _service(router: Router, retriever: Retriever) -> QAService:
    return QAService(
        router=router,
        retriever=retriever,
        context_builder=object(),
        evidence_guard=object(),
        generator=object(),
    )


def _prepared() -> PreparedSelection:
    return PreparedSelection(
        prepared_id="prepared",
        requested=AutoSelection(),
        ranked=[RankedKB(kb_id="kb", score=1.0)],
        pinned_targets=[PinnedKBTarget(kb_id="kb", version_id="v1")],
    )


_BINDING = InferenceBinding(binding_id="binding", policy=InferencePolicy.LOCAL_ONLY)
_ACCESS = AccessScope(principal_id="p", kb_ids=["kb"])


def test_retrieval_query_is_optional_and_defaults_to_none() -> None:
    signature = inspect.signature(QAService.select_and_retrieve)
    assert signature.parameters["retrieval_query"].default is None


@pytest.mark.asyncio
async def test_without_the_parameter_the_original_query_is_used_everywhere() -> None:
    router, retriever = Router(), Retriever()
    result, selected = await _service(router, retriever).select_and_retrieve(
        "original question", _prepared(), None, _BINDING, _ACCESS, top_k=3
    )

    assert result.status == SelectionStatus.RESOLVED
    assert router.calls == [("original question", "original question", 3)]
    assert retriever.merges == ["original question"]
    assert selected.question == "original question"


@pytest.mark.asyncio
async def test_a_rewritten_query_changes_only_the_search_text() -> None:
    router, retriever = Router(), Retriever()
    result, selected = await _service(router, retriever).select_and_retrieve(
        "原始问题", _prepared(), None, _BINDING, _ACCESS, top_k=2,
        retrieval_query="改写后的检索词",
    )

    assert result.status == SelectionStatus.RESOLVED
    # Authorization/candidate identity still uses the original question.
    assert router.calls == [("原始问题", "改写后的检索词", 2)]
    assert retriever.merges == ["改写后的检索词"]
    # Traceability: the retrieval is still identified by the original question.
    assert selected.question == "原始问题"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["", "   ", "\n\t"])
async def test_an_empty_rewritten_query_is_rejected(bad: str) -> None:
    router, retriever = Router(), Retriever()
    with pytest.raises(ValidationFailed):
        await _service(router, retriever).select_and_retrieve(
            "q", _prepared(), None, _BINDING, _ACCESS, top_k=1, retrieval_query=bad
        )
    assert retriever.merges == []


@pytest.mark.asyncio
async def test_router_still_verifies_the_original_prepared_query() -> None:
    """A rewritten query must not bypass the one-shot capture check."""
    router, retriever = Router(), Retriever()
    service = _service(router, retriever)
    prepared = _prepared()
    router.select_with_candidates = _mismatched(router)
    with pytest.raises(PermissionDenied):
        await service.select_and_retrieve(
            "original question", prepared, None, _BINDING, _ACCESS, top_k=1,
            retrieval_query="rewritten",
        )


def _mismatched(router: Router):
    async def call(query, prepared, context, binding, *, full_retrieval_top_k=None,
                   retrieval_query=None):
        # Simulate the router's capture check failing for a different query.
        raise PermissionDenied("use prepared knowledge selection")

    return call


class _SearchRetriever(Retriever):
    async def retrieve(self, query, scope, binding, k, **kwargs):
        self.queries.append(query)
        return []


def _search_contexts():
    from qa_contracts.answers import SearchRequest
    from qa_contracts.models import EffectiveInference, InferenceSelection
    from qa_contracts.selection import (
        AutoSelection,
        EffectiveSelection,
        PinnedKBTarget,
        ResolvedScope,
    )

    scope = ResolvedScope(
        scope_id="scope", targets=[PinnedKBTarget(kb_id="kb", version_id="v1")]
    )
    access = AccessScope(
        principal_id="p", kb_ids=["kb"],
        allowed_policies=[InferencePolicy.LOCAL_ONLY],
    )
    context = PinnedRequestContext(
        principal_id="p",
        scope_revision=1,
        inference_revision=1,
        effective_selection=EffectiveSelection(selection=AutoSelection(), source="request"),
        effective_inference=EffectiveInference(
            selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
            profile_revision="rev-1",
            source="request",
        ),
        access=access,
    )
    return scope, context, SearchRequest(question="原始问题", top_k=3)


@pytest.mark.asyncio
async def test_search_defaults_to_the_request_question() -> None:
    retriever = _SearchRetriever()
    scope, context, request = _search_contexts()
    service = _service(Router(), retriever)

    result = await service.search(request, context, scope, _BINDING)

    assert retriever.queries == ["原始问题"]
    assert result.hits == []


@pytest.mark.asyncio
async def test_search_uses_a_rewritten_retrieval_query_but_keeps_the_question() -> None:
    retriever = _SearchRetriever()
    scope, context, request = _search_contexts()
    service = _service(Router(), retriever)

    result = await service.search(
        request, context, scope, _BINDING, retrieval_query="改写后的检索词"
    )

    assert retriever.queries == ["改写后的检索词"]
    assert result.selection_result.targets == scope.targets


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["", "   ", "\n"])
async def test_search_rejects_an_empty_rewrite(bad: str) -> None:
    retriever = _SearchRetriever()
    scope, context, request = _search_contexts()
    service = _service(Router(), retriever)

    with pytest.raises(ValidationFailed):
        await service.search(request, context, scope, _BINDING, retrieval_query=bad)
    assert retriever.queries == []


@pytest.mark.asyncio
async def test_search_selected_reuses_hits_by_default() -> None:
    from qa_assistant.selection_retrieval import SelectedRetrieval

    retriever = _SearchRetriever()
    scope, context, request = _search_contexts()
    service = _service(Router(), retriever)
    selected = SelectedRetrieval(
        question="原始问题", scope=scope, binding_id=_BINDING.binding_id, hits=()
    )

    await service.search_selected(request, context, selected, _BINDING)

    # No second fetch when the caller did not ask for different text.
    assert retriever.queries == []


@pytest.mark.asyncio
async def test_search_selected_with_a_rewrite_fetches_only_the_pinned_scope() -> None:
    from qa_assistant.selection_retrieval import SelectedRetrieval

    retriever = _SearchRetriever()
    scope, context, request = _search_contexts()
    service = _service(Router(), retriever)
    selected = SelectedRetrieval(
        question="原始问题", scope=scope, binding_id=_BINDING.binding_id, hits=()
    )

    result = await service.search_selected(
        request, context, selected, _BINDING, retrieval_query="改写后的检索词"
    )

    assert retriever.queries == ["改写后的检索词"]
    assert result.resolved_scope == scope
