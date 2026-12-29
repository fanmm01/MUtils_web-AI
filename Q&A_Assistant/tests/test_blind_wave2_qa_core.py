"""1-to-1 regression tests for Wave 2 Worker B (Q&A_Assistant core 19 items)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

import pytest

from qa_assistant.answer_quality import (
    conflicting_sources,
    direct_evidence,
    source_answers,
)
from qa_assistant.calls import ModelCallRunner
from qa_assistant.context import ContextBuilder
from qa_assistant.events import AnswerEventSequenceValidator, EventSequenceError
from qa_assistant.evidence import EvidenceGuard
from qa_assistant.generation import ParseIssue, PointStreamBuffer
from qa_assistant.retrieval import FederatedRetriever, HybridRetriever
from qa_assistant.routing import KnowledgeRouter
from qa_assistant.selection_retrieval import SelectedRetrieval
from qa_assistant.service import QAService
from qa_contracts.answers import (
    AnswerEvent,
    AnswerTerminal,
    Citation,
    CitationMetadata,
    DraftFragment,
    GenerationRequest,
    Hit,
    PinnedAnswerCall,
    PinnedAnswerContext,
    PinnedRequestContext,
    PinnedSearchCall,
    PinnedTurn,
    SearchRequest,
    SourceEvidence,
    validate_answer_event_sequence_v2,
)
from qa_contracts.errors import ModelCapabilityMissing, ModelChanged
from qa_contracts.knowledge import Chunk, Locator, LocatorKind, Revision, SearchScope
from qa_contracts.models import (
    CandidateEmbedder,
    EffectiveInference,
    EmbeddingProfile,
    ExecutionLocation,
    InferenceBinding,
    InferencePolicy,
    InferenceSelection,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_contracts.operations import AccessScope
from qa_contracts.selection import (
    EffectiveSelection,
    ExplicitSelection,
    KBTarget,
    PinnedKBTarget,
    ProbeResult,
    RankedKB,
    ResolvedScope,
    SelectionStatus,
)
from qa_infrastructure.providers import ConfiguredSupportChecker

_DIGEST = "sha256:" + "a" * 64


def _identity(
    model_id: str = "local-model",
    *,
    status: str = "resolved",
) -> ModelIdentity:
    return ModelIdentity(
        model_id=model_id,
        exact_tag=f"{model_id}:1",
        digest=_DIGEST if status == "resolved" else None,
        identity_status=status,
        runtime_target_id="local",
    )


def _role(
    role: ModelRole,
    *,
    model_id: str = "local-model",
    status: str = "resolved",
    budget_tokens: int | None = 4096,
) -> RoleBinding:
    return RoleBinding(
        role=role,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=_identity(model_id, status=status),
        location=ExecutionLocation.LOCAL,
        runtime_target_id="local",
        budget_tokens=budget_tokens,
    )


def _chunk(
    text: str,
    *,
    chunk_id: str = "c1",
    kb_id: str = "kb",
    version_id: str = "v1",
    revision_id: str = "r1",
    content_hash: str | None = None,
    heading: str | None = None,
) -> Chunk:
    return Chunk(
        chunk_id=chunk_id,
        kb_id=kb_id,
        version_id=version_id,
        revision_id=revision_id,
        content_hash=content_hash
        if content_hash is not None
        else hashlib.sha256(text.encode("utf-8")).hexdigest(),
        text=text,
        locator=Locator(
            kind=LocatorKind.MARKDOWN_LINES if heading else LocatorKind.TEXT_LINES,
            heading=heading,
            start_line=1,
            end_line=max(1, len(text.splitlines())),
        ),
        ordinal=0,
    )


def _hit(chunk: Chunk, *, score: float = 1.0) -> Hit:
    return Hit(
        kb_id=chunk.kb_id,
        version_id=chunk.version_id,
        revision_id=chunk.revision_id,
        chunk_id=chunk.chunk_id,
        content_hash=chunk.content_hash,
        text=chunk.text,
        locator=chunk.locator,
        score=score,
    )


def _source(
    text: str,
    *,
    ref: int = 1,
    chunk_id: str = "c1",
    heading: str | None = None,
) -> SourceEvidence:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    citation = Citation(
        citation_id=chunk_id,
        chunk_id=chunk_id,
        kb_id="kb",
        version_id="v1",
        revision_id="r1",
        revision_digest=_DIGEST,
        content_hash=digest,
        detail_path=f"/v1/answers/a1/citations/{chunk_id}",
        locator=Locator(
            kind=LocatorKind.MARKDOWN_LINES if heading else LocatorKind.TEXT_LINES,
            heading=heading,
            start_line=1,
            end_line=max(1, len(text.splitlines())),
        ),
        quote=text,
    )
    return SourceEvidence(evidence_id=chunk_id, ref=ref, citation=citation)


class _Reader:
    def __init__(
        self,
        chunks: list[Chunk],
        *,
        neighbors: dict[str, list[Chunk]] | None = None,
        override_load_chunks: list[Chunk] | None = None,
    ) -> None:
        self._chunks = {chunk.chunk_id: chunk for chunk in chunks}
        self._neighbors = neighbors or {}
        self._override_load_chunks = override_load_chunks

    async def load_chunks(self, chunk_ids, scope, access):
        if self._override_load_chunks is not None:
            return list(self._override_load_chunks)
        return [self._chunks[cid] for cid in chunk_ids if cid in self._chunks]

    async def load_revision(self, revision_id, scope, access):
        chunk = next(c for c in self._chunks.values() if c.revision_id == revision_id)
        return Revision(
            revision_id=revision_id,
            document_id=f"doc-{revision_id}",
            normalized_text=chunk.text,
        )

    async def load_citation_metadata(self, revision_id, scope, access):
        revision = await self.load_revision(revision_id, scope, access)
        return CitationMetadata(
            revision_id=revision_id,
            revision_digest=revision.digest(),
            kb_name="KB",
            document_title=f"Doc-{revision_id}",
        )

    async def load_markdown_neighbors(self, anchors, scope, access):
        return {
            anchor.chunk_id: list(self._neighbors.get(anchor.chunk_id, []))
            for anchor in anchors
        }


def _answer_call(
    question: str = "办理时间是多久？",
    *,
    roles: list[RoleBinding] | None = None,
    binding_id: str = "binding-1",
    kb_id: str = "kb",
    version_id: str = "v1",
    scope_id: str = "scope-1",
) -> PinnedAnswerCall:
    scope = ResolvedScope(
        scope_id=scope_id, targets=[PinnedKBTarget(kb_id=kb_id, version_id=version_id)]
    )
    access = AccessScope(
        principal_id="operator",
        kb_ids=[kb_id],
        allowed_policies=[InferencePolicy.LOCAL_ONLY],
    )
    selection = EffectiveSelection(
        selection=ExplicitSelection(targets=[KBTarget(kb_id=kb_id, version_id=version_id)]),
        source="request",
    )
    inference = EffectiveInference(
        selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
        profile_revision="prof-1",
        source="request",
    )
    request = PinnedRequestContext(
        session_id="session-1",
        answer_id="answer-1",
        principal_id="operator",
        scope_revision=1,
        inference_revision=1,
        effective_selection=selection,
        effective_inference=inference,
        access=access,
    )
    context = PinnedAnswerContext(
        session_id="session-1",
        answer_id="answer-1",
        principal_id="operator",
        scope_revision=1,
        inference_revision=1,
        resolved_scope=scope,
        effective_inference=inference,
        access=access,
        current_segment_id="seg-1",
    )
    binding = InferenceBinding(
        binding_id=binding_id,
        policy=InferencePolicy.LOCAL_ONLY,
        roles=roles
        or [
            _role(ModelRole.GENERATOR),
            _role(ModelRole.SUPPORT_CHECKER),
            _role(ModelRole.TOKEN_COUNTER),
        ],
    )
    generation = GenerationRequest(
        generation_id="gen-1",
        answer_id="answer-1",
        session_id="session-1",
        scope_revision=1,
        inference_revision=1,
        binding_id=binding_id,
        question=question,
        prompt="pending",
    )
    return PinnedAnswerCall(
        generation=generation,
        context=context,
        request=request,
        resolved_scope=scope,
        binding=binding,
    )


def _search_call(question: str) -> tuple[PinnedSearchCall, RoleBinding]:
    call = _answer_call(question)
    search_ctx = call.request.model_copy(update={"session_id": None, "answer_id": None})
    search_call = PinnedSearchCall(
        request=SearchRequest(
            question=question,
            selection=call.request.effective_selection.selection,
            inference=call.request.effective_inference.selection,
        ),
        context=search_ctx,
        resolved_scope=call.resolved_scope,
        binding=call.binding,
    )
    return search_call, call.binding.require_role(ModelRole.SUPPORT_CHECKER)


class _Counter:
    def __init__(self, fixed: int | None = None) -> None:
        self.fixed = fixed

    async def count(self, request, binding):
        return self.fixed if self.fixed is not None else len(request.prompt)


class _ScriptedGenerator:
    def __init__(self, responses: dict[str, object]) -> None:
        self.responses = responses
        self.calls: list[GenerationRequest] = []

    async def stream(self, request, binding):
        self.calls.append(request)
        payload = self.responses[request.stage]
        if callable(payload):
            payload = payload(request)
        for item in payload if isinstance(payload, list) else [payload]:
            yield DraftFragment(text=item)


# ---------------------------------------------------------------------------
# 1. B-P1-07: ASCII stopword tokenization vs Han noise stripping
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("What is the database?", {"database"}),
        ("What is Java?", {"java"}),
        ("What is AI?", {"ai"}),
        ("What is API?", {"api"}),
        ("What is a domain?", {"domain"}),
        ("d100如何掷骰？", {"d100", "掷骰"}),
    ],
)
def test_b_p1_07_topical_terms_preserves_english_words(
    question: str, expected: set[str]
) -> None:
    assert EvidenceGuard._topical_terms(question) == expected


@pytest.mark.asyncio
async def test_b_p1_07_check_retrieval_no_shredded_false_match_or_empty_question() -> None:
    guard = EvidenceGuard(snapshots=None, support_checker=None)

    vase = _chunk("Buy a vase at the store.", chunk_id="c-vase")
    search_call, support_role = _search_call("What is the database?")
    decision = await guard.check_retrieval(
        [_hit(vase)], "What is the database?", support_role, _Reader([vase]), search_call
    )
    assert not decision.sufficient
    assert decision.reason == "insufficient_keyword_overlap"

    java_chunk = _chunk("Java is a statically typed programming language.", chunk_id="c-java")
    search_call, support_role = _search_call("What is Java?")
    decision = await guard.check_retrieval(
        [_hit(java_chunk)], "What is Java?", support_role, _Reader([java_chunk]), search_call
    )
    assert decision.sufficient
    assert decision.reason == "retrieved_evidence"


# ---------------------------------------------------------------------------
# 2. B-P1-16: EvidenceGuard._has_conflicts CJK boundaries + multi-year series
# ---------------------------------------------------------------------------
def test_b_p1_16_has_conflicts_cjk_numbers_and_multi_year_series() -> None:
    # CJK adjacent Arabic and Chinese numerals MUST be detected as conflicts
    assert EvidenceGuard._has_conflicts(
        [_hit(_chunk("价格为100元", chunk_id="a")), _hit(_chunk("价格为200元", chunk_id="b"))]
    )
    assert EvidenceGuard._has_conflicts(
        [
            _hit(_chunk("审核需要三天", chunk_id="a")),
            _hit(_chunk("审核需要五天", chunk_id="b")),
        ]
    )

    # Multi-year series with distinct year prefixes MUST NOT be false conflicts
    assert not EvidenceGuard._has_conflicts(
        [
            _hit(_chunk("2023 revenue was 100", chunk_id="a")),
            _hit(_chunk("2024 revenue was 200", chunk_id="b")),
        ]
    )
    assert not EvidenceGuard._has_conflicts(
        [
            _hit(_chunk("2023年营收为100万元", chunk_id="a")),
            _hit(_chunk("2024年营收为200万元", chunk_id="b")),
        ]
    )

    # Same year with conflicting values MUST still be detected
    assert EvidenceGuard._has_conflicts(
        [
            _hit(_chunk("2023 revenue was 100", chunk_id="a")),
            _hit(_chunk("2023 revenue was 200", chunk_id="b")),
        ]
    )
    assert EvidenceGuard._has_conflicts(
        [
            _hit(_chunk("2023年营收为100万元", chunk_id="a")),
            _hit(_chunk("2023年营收为200万元", chunk_id="b")),
        ]
    )
    # Single asserted year value MUST still conflict
    assert EvidenceGuard._has_conflicts(
        [
            _hit(_chunk("Company founded in 2020", chunk_id="a")),
            _hit(_chunk("Company founded in 2021", chunk_id="b")),
        ]
    )


# ---------------------------------------------------------------------------
# 3. B-P1-21: prepare_sources verifies all input hits first & prioritizes them
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_b_p1_21_prepare_sources_verifies_all_hits_before_truncation_and_neighbors() -> None:
    c1 = _chunk("First original chunk.", chunk_id="c1", heading="Section 1")
    c2 = _chunk("Second original chunk.", chunk_id="c2", heading="Section 1")
    c3 = _chunk("Third original chunk.", chunk_id="c3", heading="Section 1")
    n1 = _chunk("Neighbor one.", chunk_id="n1", heading="Section 1")
    n2 = _chunk("Neighbor two.", chunk_id="n2", heading="Section 1")

    reader = _Reader([c1, c2, c3, n1, n2], neighbors={"c1": [n1, n2]})
    guard = EvidenceGuard(snapshots=reader, support_checker=ConfiguredSupportChecker())
    call = _answer_call()

    # Tampered hit past candidate_limit MUST still fail provenance check
    tampered_c3 = _hit(c3).model_copy(update={"text": "Tampered text!"})
    with pytest.raises(ValueError, match="immutable chunk provenance"):
        await guard.prepare_sources(
            [_hit(c1), _hit(c2), tampered_c3], call, reader, candidate_limit=2
        )

    # Original hits stay prioritized over neighbors when candidate_limit == len(hits)
    sources = await guard.prepare_sources(
        [_hit(c1), _hit(c2), _hit(c3)], call, reader, candidate_limit=3
    )
    assert [s.evidence_id for s in sources] == ["c1", "c2", "c3"]

    # Neighbors fill remaining slots AFTER original hits and are verified
    sources_with_neighbors = await guard.prepare_sources(
        [_hit(c1), _hit(c2)], call, reader, candidate_limit=4
    )
    assert [s.evidence_id for s in sources_with_neighbors] == ["c1", "c2", "n1", "n2"]
    assert sources_with_neighbors[2].expanded_from_chunk_id == "c1"
    assert sources_with_neighbors[2].retrieval_score is None

    # Corrupt neighbor chunk hash MUST fail provenance check
    corrupt_n = n1.model_copy(update={"content_hash": "0" * 64})
    bad_reader = _Reader([c1, corrupt_n], neighbors={"c1": [corrupt_n]})
    with pytest.raises(ValueError, match="immutable content hash"):
        await guard.prepare_sources([_hit(c1)], call, bad_reader, candidate_limit=3)


# ---------------------------------------------------------------------------
# 4. B-P2-13: EvidenceGuard.resolve checks chunk_id and sha256(chunk.text)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_b_p2_13_resolve_checks_chunk_id_and_content_hash() -> None:
    call = _answer_call()
    good = _chunk("Original verified quote.", chunk_id="c1")
    rev = Revision(revision_id="r1", document_id="doc-r1", normalized_text=good.text)
    citation = Citation(
        citation_id="c1",
        chunk_id="c1",
        kb_id="kb",
        version_id="v1",
        revision_id="r1",
        revision_digest=rev.digest(),
        content_hash=good.content_hash,
        detail_path="/v1/answers/answer-1/citations/c1",
        locator=good.locator,
        quote=good.text,
    )

    # Wrong chunk_id returned by snapshot reader
    wrong_id_chunk = good.model_copy(update={"chunk_id": "different-chunk"})
    bad_id_reader = _Reader([good], override_load_chunks=[wrong_id_chunk])
    guard = EvidenceGuard(snapshots=bad_id_reader, support_checker=ConfiguredSupportChecker())
    with pytest.raises(ValueError, match="immutable source provenance"):
        await guard.resolve(citation, call.resolved_scope, call.request.access)

    # Forged content_hash matching neither chunk.text nor sha256
    forged_hash = "0" * 64
    forged_chunk = good.model_copy(update={"content_hash": forged_hash})
    forged_citation = citation.model_copy(update={"content_hash": forged_hash})
    forged_reader = _Reader([forged_chunk])
    guard2 = EvidenceGuard(snapshots=forged_reader, support_checker=ConfiguredSupportChecker())
    with pytest.raises(ValueError, match="immutable source provenance"):
        await guard2.resolve(forged_citation, call.resolved_scope, call.request.access)


# ---------------------------------------------------------------------------
# 5. B-P1-15: conflicting_sources skips tables & distinct qualifiers
# ---------------------------------------------------------------------------
def test_b_p1_15_conflicting_sources_handles_tables_and_qualifiers() -> None:
    # Distinct years must NOT conflict
    assert not conflicting_sources(
        "2023年和2024年营收分别是多少？",
        [
            _source("2023年营收为100万元。", ref=1, chunk_id="c1"),
            _source("2024年营收为200万元。", ref=2, chunk_id="c2"),
        ],
    )
    # Distinct numbered items must NOT conflict
    assert not conflicting_sources(
        "1号和2号水箱容量是多少？",
        [
            _source("1号水箱容量为100升。", ref=1, chunk_id="c1"),
            _source("2号水箱容量为200升。", ref=2, chunk_id="c2"),
        ],
    )
    # Markdown table rows must NOT be falsely flagged by conflicting_sources
    table = "| 编号 | 金额（元） |\n| --- | --- |\n| 1 | 100 |\n| 2 | 200 |"
    assert not conflicting_sources("表格金额总和是多少？", [_source(table)])

    # Identical subject/qualifier mapping to different asserted values MUST conflict
    assert conflicting_sources(
        "2023年营收是多少？",
        [
            _source("2023年营收为100万元。", ref=1, chunk_id="c1"),
            _source("2023年营收为200万元。", ref=2, chunk_id="c2"),
        ],
    )
    assert conflicting_sources(
        "1号水箱容量是多少？",
        [
            _source("1号水箱容量为100升。", ref=1, chunk_id="c1"),
            _source("1号水箱容量为200升。", ref=2, chunk_id="c2"),
        ],
    )


@pytest.mark.asyncio
async def test_b_p1_15_service_table_calculation_not_clobbered_by_conflicting_sources() -> None:
    table = "| 设施名称 | 额定容量（升） |\n| --- | --- |\n| 1号水箱 | 100 |\n| 2号水箱 | 200 |"
    chunk = _chunk(table, chunk_id="t1", heading="容量表")
    reader = _Reader([chunk])
    gen = _ScriptedGenerator({})
    service = QAService(
        router=object(),
        retriever=object(),
        context_builder=ContextBuilder(token_counter=_Counter()),
        evidence_guard=EvidenceGuard(snapshots=reader, support_checker=ConfiguredSupportChecker()),
        evidence_reader=reader,
        generator=gen,
        organized_answers=True,
        call_runner=ModelCallRunner(gen),
    )
    call = _answer_call("各水箱的额定容量总和是多少升？")
    events = [event async for event in service._answer_call(call, selected_hits=(_hit(chunk),))]
    validate_answer_event_sequence_v2(events, require_terminal=True)
    assert events[-1].event == "answer.completed"
    assert "300" in events[-1].data.answer.text


# ---------------------------------------------------------------------------
# 6. B-P1-18: Expanded Chinese numeral classes in _MISSING_SLOT & _field_covered
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("question", "text"),
    [
        ("申请需要多少个印章？", "申请需要两个印章。"),
        ("审批需要几天？", "审批需要两天。"),
        ("设备采购价格是多少？", "设备采购需要三千元。"),
        ("会议室在几楼？", "会议室在两楼。"),
        ("办理需要多久？", "办理需要半小时。"),
    ],
)
def test_b_p1_18_chinese_numerals_accepted_by_source_answers(
    question: str, text: str
) -> None:
    assert source_answers(question, text, _source(text))


# ---------------------------------------------------------------------------
# 7. B-P1-17: Never answer price/mismatched attribute with ticket ID on empty selection
# ---------------------------------------------------------------------------
def test_b_p1_17_direct_evidence_rejects_mismatched_attribute_and_price_id() -> None:
    ticket_id_source = _source("青松门票的编号为 10086。")
    assert direct_evidence("青松门票的价格是多少？", [ticket_id_source]) is None
    assert not source_answers(
        "青松门票的价格是多少？", ticket_id_source.citation.quote, ticket_id_source
    )
    assert direct_evidence("青松门票的退票政策是什么？", [ticket_id_source]) is None

    price_source = _source("青松门票的价格为 80 元。")
    found = direct_evidence("青松门票的价格是多少？", [price_source])
    assert found is not None and "80 元" in found.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "expected_event"),
    [
        ("青松门票的价格是多少？", "answer.refused"),
        ("青松门票的退票政策是什么？", "answer.completed"),
    ],
)
async def test_b_p1_17_empty_selection_never_answers_with_wrong_attribute(
    question: str, expected_event: str
) -> None:
    chunk = _chunk("青松门票的编号为 10086。", chunk_id="c-ticket")
    reader = _Reader([chunk])
    gen = _ScriptedGenerator({"selection": '{"selected":[],"evidence":[]}'})
    service = QAService(
        router=object(),
        retriever=object(),
        context_builder=ContextBuilder(token_counter=_Counter()),
        evidence_guard=EvidenceGuard(snapshots=reader, support_checker=ConfiguredSupportChecker()),
        evidence_reader=reader,
        generator=gen,
        organized_answers=True,
        call_runner=ModelCallRunner(gen),
    )
    call = _answer_call(question)
    events = [event async for event in service._answer_call(call, selected_hits=(_hit(chunk),))]
    validate_answer_event_sequence_v2(events, require_terminal=True)
    assert events[-1].event == expected_event
    assert not any(event.event == "answer.delta" for event in events)
    if expected_event == "answer.completed":
        final = events[-1].data.answer
        assert final.answer_mode == "source_only"
        assert final.text == ""
        assert all(not src.selected for src in final.source_evidence)


# ---------------------------------------------------------------------------
# 8. B-P1-20: rewrite_question validates binding role and unfences markdown JSON
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_b_p1_20_rewrite_question_validates_binding_and_unfences_json() -> None:
    class _FencedRewriter:
        async def stream(self, request, binding):
            yield DraftFragment(
                text='```json\n{"kind":"resolved","query":"青松门票多久有效？"}\n```'
            )

    service = QAService(
        router=object(),
        retriever=object(),
        context_builder=ContextBuilder(token_counter=_Counter(), rewriter=_FencedRewriter()),
        evidence_guard=object(),
        generator=object(),
    )
    # Unresolved LOCAL_ONLY binding MUST raise ModelChanged
    unresolved_binding = InferenceBinding(
        binding_id="b-unresolved",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[
            _role(ModelRole.TOKEN_COUNTER, status="resolved"),
            _role(ModelRole.REWRITER, status="unresolved"),
        ],
    )
    gen = GenerationRequest(
        generation_id="g1",
        answer_id="a1",
        session_id="s1",
        scope_revision=1,
        inference_revision=1,
        binding_id="b-unresolved",
        question="它多久有效？",
        prompt="opaque",
    )
    with pytest.raises(ModelChanged):
        await service.rewrite_question("它多久有效？", [], unresolved_binding, gen)

    # Resolved binding with fenced JSON succeeds cleanly
    resolved_binding = InferenceBinding(
        binding_id="b-resolved",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[
            _role(ModelRole.TOKEN_COUNTER, status="resolved"),
            _role(ModelRole.REWRITER, status="resolved"),
        ],
    )
    rewritten = await service.rewrite_question(
        "它多久有效？",
        [{"question": "青松门票的编号是什么？"}],
        resolved_binding,
        gen.model_copy(update={"binding_id": "b-resolved"}),
    )
    assert rewritten == "青松门票多久有效？"


# ---------------------------------------------------------------------------
# 9. B-P2-05: point_limit_exceeded never enters repair; answer_max_points enforced
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_b_p2_05_point_limit_exceeded_not_repaired_and_max_points_enforced() -> None:
    text = "办理规则第一项为10天。办理规则第二项为20天。办理规则第三项为30天。"
    chunk = _chunk(text, chunk_id="c1")
    reader = _Reader([chunk])
    gen = _ScriptedGenerator(
        {
            "selection": '{"selected":[1]}',
            "organization": json.dumps(
                {
                    "points": [
                        {"text": "办理规则第一项为10天。", "citation_ids": ["1"]},
                        {"text": "办理规则第二项为20天。", "citation_ids": ["1"]},
                        {"text": "办理规则第三项为30天。", "citation_ids": ["1"]},
                    ]
                },
                ensure_ascii=False,
            ),
            "organization_repair": '{"repairs":[],"abandoned":[]}',
        }
    )
    service = QAService(
        router=object(),
        retriever=object(),
        context_builder=ContextBuilder(token_counter=_Counter()),
        evidence_guard=EvidenceGuard(snapshots=reader, support_checker=ConfiguredSupportChecker()),
        evidence_reader=reader,
        generator=gen,
        organized_answers=True,
        answer_max_points=2,
        call_runner=ModelCallRunner(gen),
    )
    call = _answer_call("办理规则有哪些项？")
    events = [event async for event in service._answer_call(call, selected_hits=(_hit(chunk),))]
    validate_answer_event_sequence_v2(events, require_terminal=True)
    final = events[-1].data.answer
    assert len(final.answer_points) == 2
    assert [req.stage for req in gen.calls] == ["selection", "organization"]

    # Even if repair returns extra points, accepted count never exceeds answer_max_points=1
    gen2 = _ScriptedGenerator(
        {
            "selection": '{"selected":[1]}',
            "organization": json.dumps(
                {
                    "points": [
                        {"text": "办理规则第一项为99天。", "citation_ids": ["1"]},
                        {"text": "办理规则第二项为88天。", "citation_ids": ["1"]},
                    ]
                },
                ensure_ascii=False,
            ),
            "organization_repair": json.dumps(
                {
                    "repairs": [
                        {"point_id": "p1", "text": "办理规则第一项为10天。", "citation_ids": ["1"]},
                        {"point_id": "p2", "text": "办理规则第二项为20天。", "citation_ids": ["1"]},
                    ],
                    "abandoned": [],
                },
                ensure_ascii=False,
            ),
        }
    )
    service2 = QAService(
        router=object(),
        retriever=object(),
        context_builder=ContextBuilder(token_counter=_Counter()),
        evidence_guard=EvidenceGuard(snapshots=reader, support_checker=ConfiguredSupportChecker()),
        evidence_reader=reader,
        generator=gen2,
        organized_answers=True,
        answer_max_points=1,
        call_runner=ModelCallRunner(gen2),
    )
    events2 = [event async for event in service2._answer_call(call, selected_hits=(_hit(chunk),))]
    validate_answer_event_sequence_v2(events2, require_terminal=True)
    assert len(events2[-1].data.answer.answer_points) == 1


# ---------------------------------------------------------------------------
# 10. B-P2-06: Repair output buffered until abandoned is parsed (key-order safe)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "repair_payload",
    [
        # "repairs" BEFORE "abandoned"
        '{"repairs":[{"point_id":"p1","text":"办理时间为15个工作日。","citation_ids":["1"]}],"abandoned":["p1"]}',
        # "abandoned" BEFORE "repairs"
        '{"abandoned":["p1"],"repairs":[{"point_id":"p1","text":"办理时间为15个工作日。","citation_ids":["1"]}]}',
    ],
)
async def test_b_p2_06_abandoned_repair_target_is_never_emitted(
    repair_payload: str,
) -> None:
    chunk = _chunk("办理时间为15个工作日。申请需要身份证。", chunk_id="c1")
    reader = _Reader([chunk])
    gen = _ScriptedGenerator(
        {
            "selection": '{"selected":[1]}',
            "organization": json.dumps(
                {"points": [{"text": "办理时间为30个工作日。", "citation_ids": ["1"]}]},
                ensure_ascii=False,
            ),
            # Stream in small chunks so feed() completes the repair item before "abandoned" arrives
            "organization_repair": [
                repair_payload[i : i + 12] for i in range(0, len(repair_payload), 12)
            ],
        }
    )
    service = QAService(
        router=object(),
        retriever=object(),
        context_builder=ContextBuilder(token_counter=_Counter()),
        evidence_guard=EvidenceGuard(snapshots=reader, support_checker=ConfiguredSupportChecker()),
        evidence_reader=reader,
        generator=gen,
        organized_answers=True,
        call_runner=ModelCallRunner(gen),
    )
    call = _answer_call("办理时间和申请材料是什么？")
    events = [event async for event in service._answer_call(call, selected_hits=(_hit(chunk),))]
    validate_answer_event_sequence_v2(events, require_terminal=True)
    assert not any(event.event == "answer.delta" for event in events)
    assert events[-1].data.answer.answer_points == []
    assert events[-1].data.answer.answer_mode == "source_only"


# ---------------------------------------------------------------------------
# 11. B-P2-08: Non-organized _answer_call passes rewritten evidence_question
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_b_p2_08_non_organized_answer_passes_rewritten_question_to_prompt() -> None:
    text = "数据库连接池容量上限的配置步骤如下。"
    chunk = _chunk(text, chunk_id="c1")
    reader = _Reader([chunk])
    seen_prompts: list[str] = []

    class _Rewriter:
        async def stream(self, request, binding):
            yield DraftFragment(text="数据库连接池容量上限的配置步骤")

    class _Retriever:
        async def retrieve(self, query, scope, binding, k, **kwargs):
            return [_hit(chunk)]

    class _Checker:
        async def check(self, sentence, chunks, binding):
            return True

    class _Gen:
        async def stream(self, request, binding):
            seen_prompts.append(request.prompt)
            yield DraftFragment(
                text=json.dumps({"text": text, "citation_ids": ["c1"]}, ensure_ascii=False) + "\n"
            )

    service = QAService(
        router=object(),
        retriever=_Retriever(),
        context_builder=ContextBuilder(token_counter=_Counter(), rewriter=_Rewriter()),
        evidence_guard=EvidenceGuard(snapshots=reader, support_checker=_Checker()),
        evidence_reader=reader,
        generator=_Gen(),
        organized_answers=False,
    )
    call = _answer_call(
        "它呢？",
        roles=[
            _role(ModelRole.GENERATOR),
            _role(ModelRole.SUPPORT_CHECKER),
            _role(ModelRole.TOKEN_COUNTER),
            _role(ModelRole.REWRITER),
        ],
    )
    events = [event async for event in service._answer_call(call)]
    validate_answer_event_sequence_v2(events, require_terminal=True)
    assert events[-1].event == "answer.completed"
    assert events[-1].data.answer.question == "它呢？"
    assert seen_prompts and "数据库连接池容量上限的配置步骤" in seen_prompts[0]


# ---------------------------------------------------------------------------
# 12. B-P2-12: search_selected respects request.top_k when reusing selected.hits
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_b_p2_12_search_selected_slices_to_request_top_k() -> None:
    call = _answer_call("pool config")
    search_ctx = call.request.model_copy(update={"session_id": None, "answer_id": None})
    hits = tuple(
        _hit(_chunk(f"chunk {i}", chunk_id=f"c{i}"), score=1.0 - i * 0.1) for i in range(5)
    )
    selected = SelectedRetrieval(
        question="pool config",
        scope=call.resolved_scope,
        binding_id=call.binding.binding_id,
        hits=hits,
    )
    service = QAService(
        router=object(),
        retriever=object(),
        context_builder=object(),
        evidence_guard=object(),
        generator=object(),
    )
    result = await service.search_selected(
        SearchRequest(
            question="pool config",
            selection=call.request.effective_selection.selection,
            inference=call.request.effective_inference.selection,
            top_k=2,
        ),
        search_ctx,
        selected,
        call.binding,
    )
    assert [hit.chunk_id for hit in result.hits] == ["c0", "c1"]


# ---------------------------------------------------------------------------
# 13. B-P1-22: HybridRetriever.semantic_relevance validates reranker output
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("bad_mode", ["nan", "inf", "tamper_text", "duplicate"])
async def test_b_p1_22_semantic_relevance_validates_reranker_output(bad_mode: str) -> None:
    class _BadReranker:
        async def rank(self, query, hits, binding):
            if bad_mode == "nan":
                return [hits[0].model_copy(update={"score": float("nan")})]
            if bad_mode == "inf":
                return [hits[0].model_copy(update={"score": float("inf")})]
            if bad_mode == "tamper_text":
                return [hits[0].model_copy(update={"text": "tampered"})]
            return [hits[0], hits[0]]

    retriever = HybridRetriever(keyword_reader=object(), reranker=_BadReranker())
    binding = InferenceBinding(
        binding_id="b1",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[_role(ModelRole.RERANKER)],
    )
    hit = _hit(_chunk("real text", chunk_id="c1"))
    with pytest.raises(ValueError):
        await retriever.semantic_relevance("query", [hit], binding)


# ---------------------------------------------------------------------------
# 14. B-P2-10: FederatedRetriever vector mode order + empty fusion_rerank skip
# ---------------------------------------------------------------------------
def _embed_profile(key: str, dim: int = 2) -> EmbeddingProfile:
    ident = _identity(f"embed-{key}")
    return EmbeddingProfile(
        profile_key=key,
        model_id=ident.model_id,
        digest=ident.digest,
        dimension=dim,
        normalized=True,
        preprocessing="none",
        truncation_tokens=128,
        truncation_policy="truncate",
        identity=ident,
    )


@pytest.mark.asyncio
async def test_b_p2_10_federated_vector_preserves_dense_order_and_empty_fusion_rerank() -> None:
    shared_profile = _embed_profile("shared", 2)
    other_profile = _embed_profile("other", 3)

    a_high = _hit(_chunk("unrelated semantic passage", chunk_id="a-high", kb_id="kb-a"), score=0.99)
    a_high = a_high.model_copy(
        update={
            "retrieval_sources": ["dense"],
            "channel_ranks": {"dense": 1},
            "channel_scores": {"dense": 0.99},
        }
    )
    b_low = _hit(
        _chunk("release procedure checklist", chunk_id="b-low", kb_id="kb-b"), score=0.05
    )
    b_low = b_low.model_copy(
        update={
            "retrieval_sources": ["dense"],
            "channel_ranks": {"dense": 1},
            "channel_scores": {"dense": 0.05},
        }
    )
    b_rank2 = _hit(
        _chunk("release procedure exact words", chunk_id="b-r2", kb_id="kb-b"), score=0.01
    )
    b_rank2 = b_rank2.model_copy(
        update={
            "retrieval_sources": ["dense"],
            "channel_ranks": {"dense": 2},
            "channel_scores": {"dense": 0.01},
        }
    )

    class _EmptyKeywords:
        async def search(self, query, scope, k):
            return []

    class _DictVectors:
        def __init__(self, rows: dict[str, list[Hit]]) -> None:
            self._rows = rows

        async def search_authorized(self, vector, scope, k, **kwargs):
            return list(self._rows.get(scope.kb_id, []))[:k]

    class _FakeEmbedder:
        async def embed(self, texts, profile, binding):
            return [[1.0] + [0.0] * (profile.dimension - 1) for _ in texts]

    class _CountingReranker:
        def __init__(self) -> None:
            self.calls = 0

        async def rank(self, query, hits, binding):
            self.calls += 1
            if not hits:
                raise RuntimeError("reranker cannot score empty list")
            return list(hits)

    class _Snapshots:
        def __init__(self, scopes: dict[str, SearchScope]) -> None:
            self._scopes = scopes

        async def search_scope(self, target, access):
            return self._scopes[target.kb_id]

    class _EvidenceStub:
        async def load_chunks(self, ids, scope, access):
            return []

    # Same profile across KBs: cosine score 0.99 must beat lexical overlap 0.05
    scopes_same = {
        kb: SearchScope(
            kb_id=kb,
            version_id="v1",
            keyword_profile="zh-bm25-v1",
            index_ref=f"kw-{kb}",
            embedding_profile="shared",
            vector_index_ref=f"vec-{kb}",
            embedding_fingerprint=shared_profile,
        )
        for kb in ("kb-a", "kb-b")
    }
    embedder = _FakeEmbedder()
    hybrid_same = HybridRetriever(
        keyword_reader=_EmptyKeywords(),
        vector_reader=_DictVectors({"kb-a": [a_high], "kb-b": [b_low]}),
        embedder=embedder,
        evidence_reader=_EvidenceStub(),
    )
    fed_same = FederatedRetriever(
        retriever=hybrid_same, snapshots=_Snapshots(scopes_same), embedder=embedder
    )
    fed_same.set_retrieval_mode("vector")
    binding_same = InferenceBinding(
        binding_id="b-same",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[_role(ModelRole.RERANKER)],
        candidate_embedders=[
            CandidateEmbedder(
                kb_id=kb,
                version_id="v1",
                fingerprint=shared_profile.fingerprint(),
                binding=RoleBinding(
                    role=ModelRole.EMBEDDER,
                    policy=InferencePolicy.LOCAL_ONLY,
                    identity=shared_profile.identity,
                    location=ExecutionLocation.LOCAL,
                    runtime_target_id="local",
                ),
            )
            for kb in ("kb-a", "kb-b")
        ],
    )
    access = AccessScope(principal_id="p", kb_ids=["kb-a", "kb-b"])
    resolved = ResolvedScope(
        scope_id="s",
        targets=[
            PinnedKBTarget(kb_id="kb-a", version_id="v1"),
            PinnedKBTarget(kb_id="kb-b", version_id="v1"),
        ],
    )
    hits_same = await fed_same.retrieve(
        "release procedure checklist", resolved, binding_same, 2, access=access
    )
    assert [h.chunk_id for h in hits_same] == ["a-high", "b-low"]

    merged_same = await fed_same.merge(
        "release procedure checklist",
        {"kb-a": [a_high], "kb-b": [b_low]},
        2,
        binding_same,
    )
    assert [h.chunk_id for h in merged_same] == ["a-high", "b-low"]

    # Different profiles across KBs: rank-1 hits must outrank rank-2 lexical hits via RRF
    scopes_diff = {
        "kb-a": scopes_same["kb-a"],
        "kb-b": SearchScope(
            kb_id="kb-b",
            version_id="v1",
            keyword_profile="zh-bm25-v1",
            index_ref="kw-kb-b",
            embedding_profile="other",
            vector_index_ref="vec-kb-b",
            embedding_fingerprint=other_profile,
        ),
    }
    binding_diff = InferenceBinding(
        binding_id="b-diff",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[_role(ModelRole.RERANKER)],
        candidate_embedders=[
            CandidateEmbedder(
                kb_id="kb-a",
                version_id="v1",
                fingerprint=shared_profile.fingerprint(),
                binding=RoleBinding(
                    role=ModelRole.EMBEDDER,
                    policy=InferencePolicy.LOCAL_ONLY,
                    identity=shared_profile.identity,
                    location=ExecutionLocation.LOCAL,
                    runtime_target_id="local",
                ),
            ),
            CandidateEmbedder(
                kb_id="kb-b",
                version_id="v1",
                fingerprint=other_profile.fingerprint(),
                binding=RoleBinding(
                    role=ModelRole.EMBEDDER,
                    policy=InferencePolicy.LOCAL_ONLY,
                    identity=other_profile.identity,
                    location=ExecutionLocation.LOCAL,
                    runtime_target_id="local",
                ),
            ),
        ],
    )
    hybrid_diff = HybridRetriever(
        keyword_reader=_EmptyKeywords(),
        vector_reader=_DictVectors({"kb-a": [a_high], "kb-b": [b_low, b_rank2]}),
        embedder=embedder,
        evidence_reader=_EvidenceStub(),
    )
    fed_diff = FederatedRetriever(
        retriever=hybrid_diff, snapshots=_Snapshots(scopes_diff), embedder=embedder
    )
    fed_diff.set_retrieval_mode("vector")
    hits_diff = await fed_diff.retrieve(
        "release procedure exact words", resolved, binding_diff, 3, access=access
    )
    assert hits_diff[-1].chunk_id == "b-r2"
    assert {hits_diff[0].chunk_id, hits_diff[1].chunk_id} == {"a-high", "b-low"}

    # fusion_rerank skips calling reranker.rank on empty candidates after capability check
    reranker = _CountingReranker()
    hybrid_empty = HybridRetriever(
        keyword_reader=_EmptyKeywords(),
        vector_reader=_DictVectors({}),
        embedder=embedder,
        reranker=reranker,
        evidence_reader=_EvidenceStub(),
    )
    fed_empty = FederatedRetriever(
        retriever=hybrid_empty, snapshots=_Snapshots(scopes_same), embedder=embedder
    )
    fed_empty.set_retrieval_mode("fusion_rerank")
    assert (
        await fed_empty.retrieve("q", resolved, binding_same, 5, access=access) == []
    )
    assert await fed_empty.merge("q", {"kb-a": [], "kb-b": []}, 5, binding_same) == []
    assert reranker.calls == 0

    no_reranker_binding = binding_same.model_copy(update={"roles": []})
    with pytest.raises(ModelCapabilityMissing):
        await fed_empty.merge("q", {"kb-a": []}, 5, no_reranker_binding)


# ---------------------------------------------------------------------------
# 15. B-P2-11: KnowledgeRouter.decide resolves tied KBs when len(relevant) <= max_kbs
# ---------------------------------------------------------------------------
def test_b_p2_11_decide_resolves_tied_kbs_within_max_kbs() -> None:
    router = KnowledgeRouter(catalog=object(), snapshots=object(), retriever=object())
    ranked = [RankedKB(kb_id="kb-a", score=0.5), RankedKB(kb_id="kb-b", score=0.5)]
    probes = [
        ProbeResult(kb_id="kb-a", version_id="v1", has_evidence=True, score=0.8),
        ProbeResult(kb_id="kb-b", version_id="v2", has_evidence=True, score=0.8),
    ]
    resolved = router.decide(ranked, probes, max_kbs=2)
    assert resolved.status == SelectionStatus.RESOLVED
    assert [(t.kb_id, t.version_id) for t in resolved.targets] == [
        ("kb-a", "v1"),
        ("kb-b", "v2"),
    ]

    clarify = router.decide(ranked, probes, max_kbs=1)
    assert clarify.status == SelectionStatus.NEEDS_CLARIFICATION


# ---------------------------------------------------------------------------
# 16. B-P2-07: PointStreamBuffer rejects nested lists & propagates output/abandoned issues
# ---------------------------------------------------------------------------
def test_b_p2_07_point_stream_buffer_nested_list_and_finish_issues() -> None:
    # Nested list inside points MUST NOT unpack and bypass max_points
    nested = json.dumps(
        {
            "points": [
                [
                    {"text": "first", "citation_ids": ["1"]},
                    {"text": "second", "citation_ids": ["1"]},
                    {"text": "third", "citation_ids": ["1"]},
                ]
            ]
        }
    )
    buf = PointStreamBuffer(max_points=1)
    emitted = buf.feed(DraftFragment(text=nested))
    tail, abandoned = buf.finish()
    all_rows = emitted + tail
    assert len(all_rows) == 1
    assert isinstance(all_rows[0], ParseIssue)
    assert abandoned == []

    # Empty repairs + invalid abandoned MUST propagate ParseIssue(field_path="abandoned")
    buf2 = PointStreamBuffer(repair=True, max_points=4)
    emitted2 = buf2.feed(DraftFragment(text='{"repairs":[],"abandoned":123}'))
    tail2, abandoned2 = buf2.finish()
    assert emitted2 == []
    assert abandoned2 == []
    assert any(
        isinstance(row, ParseIssue) and row.field_path == "abandoned" for row in tail2
    )

    # Even when _stopped triggers on point_limit_exceeded, finish() propagates
    # invalid abandoned AND preserves valid abandoned / invalid envelope output
    buf3 = PointStreamBuffer(repair=True, max_points=1)
    buf3.feed(
        DraftFragment(
            text=(
                '{"repairs":['
                '{"point_id":"p1","text":"a","citation_ids":["1"]},'
                '{"point_id":"p2","text":"b","citation_ids":["1"]}'
                '],"abandoned":123}'
            )
        )
    )
    tail3, _ = buf3.finish()
    assert any(
        isinstance(row, ParseIssue) and row.field_path == "abandoned" for row in tail3
    )

    buf4 = PointStreamBuffer(repair=True, max_points=1)
    buf4.feed(
        DraftFragment(
            text=(
                '{"repairs":['
                '{"point_id":"p1","text":"a","citation_ids":["1"]},'
                '{"point_id":"p2","text":"b","citation_ids":["1"]}'
                '],"abandoned":["p1"]}'
            )
        )
    )
    tail4, abandoned4 = buf4.finish()
    assert tail4 == []
    assert abandoned4 == ["p1"]

    buf5 = PointStreamBuffer(max_points=1)
    buf5.feed(
        DraftFragment(
            text=(
                '{"points":['
                '{"text":"a","citation_ids":["1"]},'
                '{"text":"b","citation_ids":["1"]}'
                '],"extra":true}'
            )
        )
    )
    tail5, _ = buf5.finish()
    assert any(isinstance(row, ParseIssue) and row.field_path == "output" for row in tail5)


# ---------------------------------------------------------------------------
# 17. B-P2-09: AnswerEventSequenceValidator strict delta/refused/failed/cancelled rules
# ---------------------------------------------------------------------------
def _ev(seq: int, name: str, **kwargs: object) -> AnswerEvent:
    base: dict[str, object] = {
        "answer_id": "a1",
        "session_id": "s1",
        "seq": seq,
        "timestamp": datetime.now(UTC),
        "event": name,
        "scope_revision": 1,
        "inference_revision": 1,
        "data": {},
    }
    base.update(kwargs)
    return AnswerEvent(**base)


def _prefix_with_citation() -> list[AnswerEvent]:
    return [
        _ev(1, "answer.accepted"),
        _ev(2, "inference.bound", binding_id="b1"),
        _ev(
            3,
            "selection.resolved",
            binding_id="b1",
            scope_id="sc1",
            data={"status": "resolved", "targets": [{"kb_id": "kb1", "version_id": "v1"}]},
        ),
        _ev(
            4,
            "retrieval.completed",
            binding_id="b1",
            scope_id="sc1",
            data={"status": "completed"},
        ),
        _ev(5, "citation.ready", binding_id="b1", scope_id="sc1", data={"citation_id": "c1"}),
    ]


def test_b_p2_09_event_sequence_validator_strict_rules() -> None:
    # Empty citation_ids on answer.delta MUST fail
    v1 = AnswerEventSequenceValidator()
    v1.validate(_prefix_with_citation())
    with pytest.raises(EventSequenceError, match="ready citations"):
        v1.consume(
            _ev(
                6,
                "answer.delta",
                binding_id="b1",
                scope_id="sc1",
                data={"sentence_id": "s1", "text": "hello", "citation_ids": []},
            )
        )

    # Missing / empty / non-str reason on answer.refused MUST fail
    for bad_data in ({}, {"reason": ""}, {"reason": "   "}, {"reason": 123}):
        v_ref = AnswerEventSequenceValidator()
        v_ref.validate(_prefix_with_citation()[:4])
        with pytest.raises(EventSequenceError, match="non-empty reason"):
            v_ref.consume(
                _ev(5, "answer.refused", binding_id="b1", scope_id="sc1", data=bad_data)
            )

    # answer.refused after answer.delta MUST fail
    v2 = AnswerEventSequenceValidator()
    v2.validate(_prefix_with_citation())
    v2.consume(
        _ev(
            6,
            "answer.delta",
            binding_id="b1",
            scope_id="sc1",
            data={"sentence_id": "s1", "text": "hello", "citation_ids": ["c1"]},
        )
    )
    with pytest.raises(EventSequenceError, match="cannot follow answer.delta"):
        v2.consume(
            _ev(
                7,
                "answer.refused",
                binding_id="b1",
                scope_id="sc1",
                data={"reason": "no_evidence"},
            )
        )

    # answer.failed / answer.cancelled after answer.delta require incomplete=True
    for terminal_event in ("answer.failed", "answer.cancelled"):
        for bad_data in ({}, {"incomplete": False}, {"incomplete": "true"}):
            with pytest.raises(EventSequenceError, match="incomplete=True"):
                v2.consume(
                    _ev(7, terminal_event, binding_id="b1", scope_id="sc1", data=bad_data)
                )
        v_ok = v2._copy()
        v_ok.consume(
            _ev(7, terminal_event, binding_id="b1", scope_id="sc1", data={"incomplete": True})
        )
        assert v_ok.terminal


# ---------------------------------------------------------------------------
# 18. B-P2-14: ContextBuilder.rewrite_pinned validation & post-loop negative count
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_b_p2_14_rewrite_pinned_and_negative_post_loop_count() -> None:
    class _StubRewriter:
        async def stream(self, request, binding):
            yield DraftFragment(text="rewritten query")

    call = _answer_call(
        "它呢？",
        roles=[
            _role(ModelRole.GENERATOR),
            _role(ModelRole.SUPPORT_CHECKER),
            _role(ModelRole.TOKEN_COUNTER),
            _role(ModelRole.REWRITER),
        ],
    )
    builder = ContextBuilder(token_counter=_Counter(), rewriter=_StubRewriter())

    # Mismatched binding MUST raise ValueError
    other_binding = call.binding.model_copy(update={"binding_id": "other-binding"})
    with pytest.raises(ValueError, match="immutable binding"):
        await builder.rewrite_pinned("它呢？", [], other_binding, call)

    # Non-completed / wrong-segment / wrong-scope turns MUST raise ValueError
    base_turn = PinnedTurn(
        turn_id="t1",
        answer_id="a-prev",
        question="之前的问题",
        answer_text="之前的回答",
        terminal=AnswerTerminal.COMPLETED,
        scope_revision=call.request.scope_revision,
        inference_revision=call.request.inference_revision,
        resolved_scope=call.resolved_scope,
        effective_inference=call.request.effective_inference,
        segment_id=call.context.current_segment_id,
    )
    for bad_turn in (
        base_turn.model_copy(update={"terminal": AnswerTerminal.FAILED}),
        base_turn.model_copy(update={"segment_id": "other-segment"}),
        base_turn.model_copy(
            update={
                "resolved_scope": ResolvedScope(
                    scope_id="other-scope",
                    targets=[PinnedKBTarget(kb_id="kb-other", version_id="v9")],
                )
            }
        ),
        base_turn.model_copy(update={"scope_revision": 99}),
        base_turn.model_copy(update={"inference_revision": 99}),
    ):
        with pytest.raises(ValueError, match="completed turns from the pinned scope"):
            await builder.rewrite_pinned("它呢？", [bad_turn], call.binding, call)

    # Valid turn succeeds
    assert (
        await builder.rewrite_pinned("它呢？", [base_turn], call.binding, call)
        == "rewritten query"
    )

    # build_generation_prompt with turns=[] MUST reject negative post-loop count
    neg_builder = ContextBuilder(token_counter=_Counter(fixed=-5))
    with pytest.raises(ValueError, match="negative count"):
        await neg_builder.build_generation_prompt(
            call, call.generation.question, [_chunk("evidence")], 4096
        )


# ---------------------------------------------------------------------------
# 19. B-P2-15: ModelCallRunner._steps bounded with LRU eviction and clear()
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_b_p2_15_model_call_runner_steps_bounded_and_clearable() -> None:
    class _FastGen:
        async def stream(self, request, binding):
            yield DraftFragment(text="ok")

    runner = ModelCallRunner(_FastGen())
    role = _role(ModelRole.GENERATOR)
    total = ModelCallRunner._MAX_TRACKED_ANSWERS + 50
    for idx in range(total):
        req = GenerationRequest(
            generation_id=f"gen-{idx}",
            answer_id=f"ans-{idx}",
            session_id="s1",
            scope_revision=1,
            inference_revision=1,
            binding_id="b1",
            question="q",
            prompt="p",
        )
        assert await runner.collect(req, role) == "ok"

    assert len(runner._steps) == ModelCallRunner._MAX_TRACKED_ANSWERS
    assert "ans-0" not in runner._steps
    assert f"ans-{total - 1}" in runner._steps

    runner.clear(f"ans-{total - 1}")
    assert f"ans-{total - 1}" not in runner._steps
    assert len(runner._steps) == ModelCallRunner._MAX_TRACKED_ANSWERS - 1


# ---------------------------------------------------------------------------
# Wave 4B 1-to-1 regression tests (answer_quality, evidence, service, generation)
# ---------------------------------------------------------------------------
def test_w4b_07_conflicting_sources_clauses_dates_and_duration_units() -> None:
    # Multi-clause conflict on earlier predicate
    assert conflicting_sources(
        "2023年年度费用是多少？",
        [
            _source("2023年年度费用为100元，共2项", ref=1, chunk_id="c1"),
            _source("2023年年度费用为200元，共2项", ref=2, chunk_id="c2"),
        ],
    )
    # Distinct years with distinct trailing counts must not falsely conflict
    assert not conflicting_sources(
        "年度费用是多少？",
        [
            _source("2023年年度费用为100元，共2项", ref=1, chunk_id="c1"),
            _source("2024年年度费用为200元，共3项", ref=2, chunk_id="c2"),
        ],
    )
    # Month+Day date qualifier prevents false conflict across different calendar days
    assert not conflicting_sources(
        "活动人数是多少？",
        [
            _source("2023年10月1日活动人数100人", ref=1, chunk_id="c1"),
            _source("2023年10月2日活动人数200人", ref=2, chunk_id="c2"),
        ],
    )
    assert conflicting_sources(
        "活动人数是多少？",
        [
            _source("2023年10月1日活动人数100人", ref=1, chunk_id="c1"),
            _source("2023年10月1日活动人数200人", ref=2, chunk_id="c2"),
        ],
    )
    # P3 note: 年 and 个月 recognized as duration units in _field_covered
    assert source_answers("有效期是多久？", "有效期为三年。", _source("有效期为三年。"))
    assert source_answers("有效期是多久？", "有效期为三个月。", _source("有效期为三个月。"))


def test_w4b_08_has_conflicts_canonical_values_iso_dates_year_prefix_ordinals_negatives() -> None:
    # Equivalent numeral representations do not falsely conflict
    assert not EvidenceGuard._has_conflicts(
        [_hit(_chunk("审核需要三天", chunk_id="a")), _hit(_chunk("审核需要3天", chunk_id="b"))]
    )
    assert not EvidenceGuard._has_conflicts(
        [
            _hit(_chunk("Limit is 5 items", chunk_id="a")),
            _hit(_chunk("Limit is five items", chunk_id="b")),
        ]
    )
    assert not EvidenceGuard._has_conflicts(
        [_hit(_chunk("价格为1000元", chunk_id="a")), _hit(_chunk("价格为1,000元", chunk_id="b"))]
    )
    # Full ISO dates are qualifiers
    assert not EvidenceGuard._has_conflicts(
        [_hit(_chunk("2023-01-01", chunk_id="a")), _hit(_chunk("2023-01-02", chunk_id="b"))]
    )
    assert not EvidenceGuard._has_conflicts(
        [
            _hit(_chunk("2023-01-01 活动人数100人", chunk_id="a")),
            _hit(_chunk("2023-01-02 活动人数200人", chunk_id="b")),
        ]
    )
    # Year prefix (in/for/by/during/fy) overrides following noun like users
    assert not EvidenceGuard._has_conflicts(
        [
            _hit(_chunk("In 2023 users reached 100", chunk_id="a")),
            _hit(_chunk("In 2024 users reached 200", chunk_id="b")),
        ]
    )
    assert EvidenceGuard._has_conflicts(
        [
            _hit(_chunk("In 2023 users reached 100", chunk_id="a")),
            _hit(_chunk("In 2023 users reached 200", chunk_id="b")),
        ]
    )
    # Ordinal/step qualifiers never fall back to asserted values
    assert not EvidenceGuard._has_conflicts(
        [
            _hit(_chunk("第1步完成安装", chunk_id="a")),
            _hit(_chunk("第2步完成安装", chunk_id="b")),
        ]
    )
    # Unary negative numbers conflict with positive counterparts
    assert EvidenceGuard._has_conflicts(
        [_hit(_chunk("温度为-10度", chunk_id="a")), _hit(_chunk("温度为10度", chunk_id="b"))]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "chunk_text"),
    [
        ("儿童票的价格是多少？", "成人票的价格是 100 元。"),
        ("门票价格在节假日如何优惠？", "普通门票价格为 50 元。"),
        ("博物馆门票的收费标准适用于哪些人群？", "门票收费为 50 元。"),
    ],
)
async def test_w4b_09_entity_mismatch_and_policy_questions_never_answer_organized(
    question: str, chunk_text: str
) -> None:
    assert direct_evidence(question, [_source(chunk_text)]) is None
    chunk = _chunk(chunk_text, chunk_id="c1")
    reader = _Reader([chunk])
    gen = _ScriptedGenerator({"selection": '{"selected":[],"evidence":[]}'})
    service = QAService(
        router=object(),
        retriever=object(),
        context_builder=ContextBuilder(token_counter=_Counter()),
        evidence_guard=EvidenceGuard(snapshots=reader, support_checker=ConfiguredSupportChecker()),
        evidence_reader=reader,
        generator=gen,
        organized_answers=True,
        call_runner=ModelCallRunner(gen),
    )
    call = _answer_call(question)
    events = [event async for event in service._answer_call(call, selected_hits=(_hit(chunk),))]
    validate_answer_event_sequence_v2(events, require_terminal=True)
    assert not any(event.event == "answer.delta" for event in events)
    if events[-1].event == "answer.completed":
        final = events[-1].data.answer
        assert final.answer_mode == "source_only"
        assert final.text == ""
    else:
        assert events[-1].event == "answer.refused"


@pytest.mark.asyncio
async def test_w4b_09_empty_selection_recovery_passes_question_to_live_judge() -> None:
    chunk = _chunk("中央 C 的 MIDI 编号是 60。", chunk_id="c-midi")
    reader = _Reader([chunk])
    seen_prompts: list[str] = []

    async def _reject_judge(request, binding, role):
        seen_prompts.append(request.prompt)
        return '{"supported":false}'

    gen = _ScriptedGenerator({"selection": '{"selected":[],"evidence":[]}'})
    service = QAService(
        router=object(),
        retriever=object(),
        context_builder=ContextBuilder(token_counter=_Counter()),
        evidence_guard=EvidenceGuard(
            snapshots=reader,
            support_checker=ConfiguredSupportChecker(call_runner=_reject_judge),
        ),
        evidence_reader=reader,
        generator=gen,
        organized_answers=True,
        call_runner=ModelCallRunner(gen),
    )
    call = _answer_call("中央 C 的 MIDI 编号是什么？")
    events = [event async for event in service._answer_call(call, selected_hits=(_hit(chunk),))]
    validate_answer_event_sequence_v2(events, require_terminal=True)
    assert seen_prompts and "中央 C 的 MIDI 编号是什么？" in seen_prompts[0]
    assert events[-1].event == "answer.completed"
    assert events[-1].data.answer.answer_mode == "source_only"
    assert events[-1].data.answer.text == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fenced_payload",
    [
        '```json\r\n{"kind":"resolved","query":"青松门票多久有效？"}\r\n```',
        '```json \n{"kind":"resolved","query":"青松门票多久有效？"}\n```  ',
    ],
)
async def test_w4b_10_crlf_fenced_json_in_rewrite_and_point_stream_buffer(
    fenced_payload: str,
) -> None:
    class _FencedRewriter:
        async def stream(self, request, binding):
            yield DraftFragment(text=fenced_payload)

    service = QAService(
        router=object(),
        retriever=object(),
        context_builder=ContextBuilder(token_counter=_Counter(), rewriter=_FencedRewriter()),
        evidence_guard=object(),
        generator=object(),
    )
    binding = InferenceBinding(
        binding_id="b-crlf",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[
            _role(ModelRole.TOKEN_COUNTER, status="resolved"),
            _role(ModelRole.REWRITER, status="resolved"),
        ],
    )
    gen = GenerationRequest(
        generation_id="g-crlf",
        answer_id="a-crlf",
        session_id="s-crlf",
        scope_revision=1,
        inference_revision=1,
        binding_id="b-crlf",
        question="它多久有效？",
        prompt="opaque",
    )
    rewritten = await service.rewrite_question(
        "它多久有效？", [{"question": "青松门票的编号是什么？"}], binding, gen
    )
    assert rewritten == "青松门票多久有效？"

    # PointStreamBuffer with CRLF fenced JSON produces no false envelope errors
    buf = PointStreamBuffer(max_points=4)
    emitted = buf.feed(
        DraftFragment(
            text='```json\r\n{"points":[{"text":"办理时间为15个工作日。","citation_ids":["1"]}]}\r\n```'
        )
    )
    tail, abandoned = buf.finish()
    assert len(emitted) == 1 and not isinstance(emitted[0], ParseIssue)
    assert tail == [] and abandoned == []

    # Repair mode with CRLF fenced JSON preserves abandoned cleanly
    buf_rep = PointStreamBuffer(repair=True, max_points=4)
    buf_rep.feed(
        DraftFragment(
            text=(
                '```json\r\n'
                '{"repairs":[{"point_id":"p1","text":"办理时间为15个工作日。","citation_ids":["1"]}],'
                '"abandoned":["p1"]}\r\n'
                '```'
            )
        )
    )
    tail_rep, abandoned_rep = buf_rep.finish()
    assert tail_rep == [] and abandoned_rep == ["p1"]


def test_w4c_direct_evidence_no_de_entity_discount_and_latin_a_prefix() -> None:
    from qa_assistant.answer_quality import direct_evidence

    src_adult = _source("成人票价格是 100 元。", heading="门票")
    assert direct_evidence("儿童票价格是多少？", [src_adult]) is None
    assert (
        direct_evidence("老人票票价是多少？", [_source("成人票票价为 100 元。", heading="门票")])
        is None
    )
    src_regular = _source("普通门票价格为 50 元。", heading="门票")
    assert direct_evidence("门票价格在节假日打几折？", [src_regular]) is None

    src_b_dev = _source("B设备的价格是 100 元。", heading="设备")
    assert direct_evidence("A设备的价格是多少？", [src_b_dev]) is None
    src_a_dev = _source("A设备的价格是 100 元。", heading="设备")
    assert direct_evidence("A设备的价格是多少？", [src_a_dev]) is not None
    src_b_hall = _source("B馆的开放时间是 9:00。", heading="开放")
    assert direct_evidence("A馆的开放时间是什么？", [src_b_hall]) is None
