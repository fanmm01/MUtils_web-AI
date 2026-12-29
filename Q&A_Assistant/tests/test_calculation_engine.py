"""Comprehensive tests for the deterministic server-side calculation engine."""

from __future__ import annotations

import hashlib
from decimal import Decimal

import pytest

from qa_assistant.calculation import (
    arithmetic_kind,
    convert_quantity,
    derive_calculation,
    make_quantity,
    parse_number,
)
from qa_assistant.calls import ModelCallRunner
from qa_assistant.context import ContextBuilder
from qa_assistant.evidence import EvidenceGuard
from qa_assistant.service import QAService
from qa_contracts.answers import (
    Citation,
    CitationMetadata,
    DraftFragment,
    GenerationRequest,
    Hit,
    PinnedAnswerCall,
    PinnedAnswerContext,
    PinnedRequestContext,
    SourceEvidence,
    validate_answer_event_sequence_v2,
)
from qa_contracts.knowledge import Chunk, Locator, LocatorKind, Revision
from qa_contracts.models import (
    EffectiveInference,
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
    ResolvedScope,
)
from qa_infrastructure.providers import ConfiguredSupportChecker


def _make_source(
    quote: str,
    *,
    ref: int = 1,
    chunk_id: str = "chunk-1",
    heading: str | None = None,
    version_id: str = "v1",
    revision_id: str = "r1",
    expanded_from_chunk_id: str | None = None,
) -> SourceEvidence:
    locator = Locator(
        kind=LocatorKind.MARKDOWN_LINES,
        heading=heading,
        start_line=1,
        end_line=max(1, len(quote.splitlines())),
    )
    digest = "sha256:" + hashlib.sha256(quote.encode()).hexdigest()
    citation = Citation(
        citation_id=f"cit-{chunk_id}",
        kb_id="kb",
        chunk_id=chunk_id,
        version_id=version_id,
        revision_id=revision_id,
        revision_digest=digest,
        content_hash=hashlib.sha256(quote.encode()).hexdigest(),
        detail_path=f"/kb/doc/{chunk_id}",
        locator=locator,
        quote=quote,
    )
    return SourceEvidence(
        ref=ref,
        evidence_id=chunk_id,
        citation=citation,
        expanded_from_chunk_id=expanded_from_chunk_id,
    )


class _MultiChunkReader:
    def __init__(self, chunks: list[Chunk]):
        self._chunks = {c.chunk_id: c for c in chunks}
        self._revisions = {
            c.revision_id: Revision(
                revision_id=c.revision_id,
                document_id=f"doc-{c.revision_id}",
                normalized_text=c.text,
            )
            for c in chunks
        }

    async def load_chunks(self, ids, scope, access):
        return [self._chunks[i] for i in ids if i in self._chunks]

    async def load_revision(self, revision_id, scope, access):
        return self._revisions[revision_id]

    async def load_citation_metadata(self, revision_id, scope, access):
        rev = self._revisions[revision_id]
        return CitationMetadata(
            revision_id=revision_id,
            revision_digest=rev.digest(),
            kb_name="综合手册",
            document_title=f"手册-{revision_id}",
        )


class _Counter:
    async def count(self, request, binding):
        return len(request.prompt)


class _NoCallGenerator:
    def __init__(self):
        self.calls = []

    async def stream(self, request, binding):
        self.calls.append(request)
        yield DraftFragment(text='{"selected":[]}')


async def _run_multi_chunk(
    question: str,
    chunks_spec: list[tuple[str, str, str | None]],
):
    """Run QAService._answer_call across one or more chunks: (chunk_id, text, heading)."""
    chunks = []
    hits = []
    for idx, (cid, text, heading) in enumerate(chunks_spec):
        rev_id = f"r{idx + 1}"
        loc = Locator(
            kind=LocatorKind.MARKDOWN_LINES,
            heading=heading,
            start_line=1,
            end_line=max(1, len(text.splitlines())),
        )
        content_hash = hashlib.sha256(text.encode()).hexdigest()
        chunk = Chunk(
            chunk_id=cid,
            kb_id="kb",
            version_id="v1",
            revision_id=rev_id,
            content_hash=content_hash,
            text=text,
            ordinal=idx,
            locator=loc,
        )
        chunks.append(chunk)
        hits.append(
            Hit(
                chunk_id=cid,
                kb_id="kb",
                version_id="v1",
                revision_id=rev_id,
                content_hash=content_hash,
                text=text,
                locator=loc,
                score=1.0 - idx * 0.05,
            )
        )

    reader = _MultiChunkReader(chunks)
    generator = _NoCallGenerator()
    identity = ModelIdentity(
        model_id="small",
        exact_tag="small:1",
        digest="sha256:" + "a" * 64,
        identity_status="resolved",
        runtime_target_id="local",
    )
    binding = InferenceBinding(
        binding_id="binding",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[
            RoleBinding(
                role=role,
                identity=identity,
                policy=InferencePolicy.LOCAL_ONLY,
                runtime_target_id="local",
            )
            for role in (ModelRole.GENERATOR, ModelRole.SUPPORT_CHECKER, ModelRole.TOKEN_COUNTER)
        ],
    )
    access = AccessScope(
        principal_id="operator", kb_ids=["kb"], allowed_policies=[InferencePolicy.LOCAL_ONLY]
    )
    selection = EffectiveSelection(
        selection=ExplicitSelection(targets=[KBTarget(kb_id="kb", version_id="v1")]),
        source="request",
    )
    inference = EffectiveInference(
        selection=InferenceSelection(), profile_revision="profile1", source="request"
    )
    scope = ResolvedScope(scope_id="scope", targets=[PinnedKBTarget(kb_id="kb", version_id="v1")])
    request = PinnedRequestContext(
        session_id="session",
        answer_id="answer",
        principal_id="operator",
        scope_revision=1,
        inference_revision=1,
        effective_selection=selection,
        effective_inference=inference,
        access=access,
    )
    context = PinnedAnswerContext(
        session_id="session",
        answer_id="answer",
        principal_id="operator",
        scope_revision=1,
        inference_revision=1,
        effective_inference=inference,
        access=access,
        resolved_scope=scope,
        current_segment_id="segment",
    )
    generation = GenerationRequest(
        generation_id="gen-1",
        answer_id="answer",
        session_id="session",
        scope_revision=1,
        inference_revision=1,
        binding_id="binding",
        question=question,
        prompt="pending",
    )
    call = PinnedAnswerCall(
        generation=generation,
        context=context,
        request=request,
        resolved_scope=scope,
        binding=binding,
    )
    service = QAService(
        router=object(),
        retriever=object(),
        context_builder=ContextBuilder(token_counter=_Counter()),
        evidence_guard=EvidenceGuard(snapshots=reader, support_checker=ConfiguredSupportChecker()),
        evidence_reader=reader,
        generator=generator,
        organized_answers=True,
        context_tokens=16000,
        call_runner=ModelCallRunner(generator),
    )
    events = [event async for event in service._answer_call(call, selected_hits=tuple(hits))]
    validate_answer_event_sequence_v2(events, require_terminal=True)
    return events, generator


# ---------------------------------------------------------------------------
# 1. Number Parser & Dimensional Unit Converter Unit Tests
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("0", Decimal("0")),
        ("35", Decimal("35")),
        ("12.5", Decimal("12.5")),
        ("半", Decimal("0.5")),
        ("一", Decimal("1")),
        ("两", Decimal("2")),
        ("十", Decimal("10")),
        ("十五", Decimal("15")),
        ("三十", Decimal("30")),
        ("三十五", Decimal("35")),
        ("一百二十", Decimal("120")),
        ("一点五", Decimal("1.5")),
        ("两千零五", Decimal("2005")),
    ],
)
def test_parse_number_arabic_and_chinese(token, expected):
    assert parse_number(token) == expected


def test_convert_quantity_same_and_cross_dimension():
    q_vol = make_quantity(Decimal("80"), "升")
    assert q_vol is not None
    ml = convert_quantity(q_vol, "毫升")
    assert ml is not None and ml.value == Decimal("80000") and ml.unit == "毫升"

    q_len = make_quantity(Decimal("50"), "cm")
    assert q_len is not None and q_len.unit == "厘米"
    m = convert_quantity(q_len, "米")
    assert m is not None and m.value == Decimal("0.5") and m.unit == "米"

    # Cross-dimension and workday isolation must fail closed
    assert convert_quantity(q_vol, "米") is None
    q_wd = make_quantity(Decimal("30"), "个工作日")
    assert q_wd is not None and q_wd.unit == "工作日"
    assert convert_quantity(q_wd, "小时") is None


# ---------------------------------------------------------------------------
# 2. Multi-Step Chained Arithmetic & Percentage Operations
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("question", "quote", "expected"),
    [
        # Classic single-step backward compatibility
        (
            "比中央 C 高一个八度的 MIDI 编号是多少？",
            "- MIDI 编号：C4 = 60，中央 C，每八度差 12",
            "72（60 + 12）",
        ),
        (
            "按原文，循环水箱增加一个标准装水刻度后，总水量是多少升？",
            "循环水箱的容量为 80 升。每增加一个标准装水刻度，增加 5 升。",
            "85升（80 + 5）",
        ),
        # U10 holdout question: percentage up + halve
        (
            "循环水箱的容量扩大百分之三十五之后，再减半是多少升？",
            "循环水箱的容量为 80 升。",
            "54升（80 × (1 + 35%) ÷ 2）",
        ),
        # Multi-step named step (2 octaves)
        (
            "比中央 C 高两个八度的 MIDI 编号是多少？",
            "- MIDI 编号：C4 = 60，中央 C，每八度差 12",
            "84（60 + 2 × 12）",
        ),
        # 3-step chain with parenthesization: (80 - 10) * 2 * (1 - 25%) = 105
        (
            "循环水箱的容量先减 10 升，再翻倍，再减少 25% 是多少升？",
            "循环水箱的容量为 80 升。",
            "105升（(80 − 10) × 2 × (1 − 25%)）",
        ),
        # Mixed-unit arithmetic within same dimension (m + cm)
        (
            "设备配额增加 50 厘米是多少米？",
            "设备配额为 36 米。",
            "36.5米（36 + 0.5）",
        ),
        # Mixed-unit with ASCII unit + final output unit conversion
        (
            "设备配额减少 50 cm 后是多少厘米？",
            "设备配额为 36 米。",
            "3550厘米（(36 − 0.5) × 100）",
        ),
        # Repeating decimal rounded to 4 decimals with "约" prefix
        (
            "循环水箱的容量除以 3 是多少升？",
            "循环水箱的容量为 80 升。",
            "约26.6667升（80 ÷ 3）",
        ),
        # Percentage-of operator
        (
            "循环水箱的容量的 25% 是多少升？",
            "循环水箱的容量为 80 升。",
            "20升（80 × 25%）",
        ),
    ],
)
@pytest.mark.asyncio
async def test_chained_and_percentage_calculations_via_service(question, quote, expected):
    events, generator = await _run_multi_chunk(question, [("c1", quote, "参数")])
    assert events[-1].event == "answer.completed"
    answer = events[-1].data.answer
    assert answer.text.strip() == expected
    assert generator.calls == []
    assert len(answer.citations) == 1
    assert answer.citations[0].quote == quote
    assert [e.event for e in events][-3:] == [
        "citation.ready", "answer.delta", "answer.completed",
    ]


# ---------------------------------------------------------------------------
# 3. Pure Dimensional Unit Conversion
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("question", "quote", "expected"),
    [
        (
            "循环水箱的容量换算成毫升是多少？",
            "循环水箱的容量为 80 升。",
            "80000毫升（80升 × 1000）",
        ),
        (
            "储物柜最多可存放物品多少分钟？",
            "储物柜最多可存放物品 48 小时。",
            "2880分钟（48小时 × 60）",
        ),
        (
            "设备配额折合成厘米是多少？",
            "设备配额为 36 米。",
            "3600厘米（36米 × 100）",
        ),
    ],
)
@pytest.mark.asyncio
async def test_pure_unit_conversion_via_service(question, quote, expected):
    events, generator = await _run_multi_chunk(question, [("c1", quote, "规格")])
    assert events[-1].event == "answer.completed"
    assert events[-1].data.answer.text.strip() == expected
    assert generator.calls == []


def test_same_unit_lookup_does_not_trigger_conversion():
    src = _make_source("循环水箱的容量为 80 升。", heading="水箱规格")
    assert arithmetic_kind("循环水箱的容量是多少升？", [src]) == ""


# ---------------------------------------------------------------------------
# 4. Single-Table & Cross-Table Markdown Numeric Aggregation
# ---------------------------------------------------------------------------
TABLE_CHUNK_1 = """| 设施名称 | 额定容量（升） | 巡检周期（天） |
| --- | --- | --- |
| A号水箱 | 80 | 7 |
| B号水箱 | 120 | 14 |"""

TABLE_CHUNK_2 = """| 设施名称 | 额定容量（升） | 巡检周期（天） |
| --- | --- | --- |
| B号水箱 | 120 | 14 |
| C号水箱 | 100 | 7 |"""

TABLE_CHUNK_UNIT_MIX = """| 设施名称 | 额定容量 |
| --- | --- |
| D号水箱 | 50000 毫升 |"""

TABLE_CHUNK_CONFLICT = """| 设施名称 | 额定容量（升） |
| --- | --- |
| A号水箱 | 95 |"""


@pytest.mark.asyncio
async def test_cross_table_sum_deduplicates_rows_and_cites_both_chunks():
    events, generator = await _run_multi_chunk(
        "各水箱的额定容量总和是多少升？",
        [("t1", TABLE_CHUNK_1, "水箱清单上"), ("t2", TABLE_CHUNK_2, "水箱清单下")],
    )
    assert events[-1].event == "answer.completed"
    answer = events[-1].data.answer
    assert answer.text.strip() == "300升（80 + 120 + 100）"
    assert generator.calls == []
    assert {c.chunk_id for c in answer.citations} == {"t1", "t2"}


@pytest.mark.asyncio
async def test_cross_table_avg_max_min_diff_and_unit_normalization():
    # Average across two chunks
    events, gen = await _run_multi_chunk(
        "各水箱的额定容量平均值是多少升？",
        [("t1", TABLE_CHUNK_1, "表1"), ("t2", TABLE_CHUNK_2, "表2")],
    )
    assert events[-1].data.answer.text.strip() == "100升（(80 + 120 + 100) ÷ 3）"
    assert gen.calls == []

    # Max across two chunks
    events, _ = await _run_multi_chunk(
        "额定容量最高的是哪一个，是多少升？",
        [("t1", TABLE_CHUNK_1, "表1"), ("t2", TABLE_CHUNK_2, "表2")],
    )
    assert events[-1].data.answer.text.strip() == "B号水箱：120升（对比 80升、120升、100升）"

    # Min across two chunks
    events, _ = await _run_multi_chunk(
        "额定容量最低的是哪一个，是多少升？",
        [("t1", TABLE_CHUNK_1, "表1"), ("t2", TABLE_CHUNK_2, "表2")],
    )
    assert events[-1].data.answer.text.strip() == "A号水箱：80升（对比 80升、120升、100升）"

    # Cross-table row diff (C in t2 vs A in t1)
    events, _ = await _run_multi_chunk(
        "C号水箱比A号水箱的额定容量多多少升？",
        [("t1", TABLE_CHUNK_1, "表1"), ("t2", TABLE_CHUNK_2, "表2")],
    )
    assert events[-1].data.answer.text.strip() == "20升（100 − 80）"
    assert {c.chunk_id for c in events[-1].data.answer.citations} == {"t1", "t2"}

    # Mixed units across tables (80L + 120L + 50000mL = 250L)
    events, _ = await _run_multi_chunk(
        "各水箱的额定容量总和是多少升？",
        [("t1", TABLE_CHUNK_1, "表1"), ("t3", TABLE_CHUNK_UNIT_MIX, "表3")],
    )
    assert events[-1].data.answer.text.strip() == "250升（80 + 120 + 50）"
    assert {c.chunk_id for c in events[-1].data.answer.citations} == {"t1", "t3"}


@pytest.mark.asyncio
async def test_cross_table_conflicting_row_values_refuses_with_conflict():
    events, generator = await _run_multi_chunk(
        "各水箱的额定容量总和是多少升？",
        [("t1", TABLE_CHUNK_1, "表1"), ("t_bad", TABLE_CHUNK_CONFLICT, "表2")],
    )
    assert events[-1].event == "answer.refused"
    assert events[-1].data.reason == "conflicting_evidence"
    assert generator.calls == []
    assert not any(e.event in {"answer.delta", "citation.ready"} for e in events)


# ---------------------------------------------------------------------------
# 5. Fail-Closed Safety Guardrails
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("question", "quote", "expected_reason"),
    [
        # Explicit unsupported operators
        ("循环水箱容量的平方根是多少？", "循环水箱的容量为 80 升。", "unsupported_calculation"),
        ("循环水箱容量的标准差是多少？", "循环水箱的容量为 80 升。", "unsupported_calculation"),
        ("循环水箱容量除以 0 是多少？", "循环水箱的容量为 80 升。", "unsupported_calculation"),
        ("循环水箱容量除以零是多少？", "循环水箱的容量为 80 升。", "unsupported_calculation"),
        # Exceeding MAX_CHAIN_STEPS (7 steps > 6)
        (
            "循环水箱的容量加 1 升再加 1 升再加 1 升再加 1 升再加 1 升再加 1 升再加 1 升是多少升？",
            "循环水箱的容量为 80 升。",
            "unsupported_calculation",
        ),
        # Cross-dimension arithmetic (米 + 升)
        (
            "设备配额增加 5 升是多少米？",
            "设备配额为 36 米。",
            "insufficient_calculation_evidence",
        ),
        # Workday -> hour conversion strictly forbidden
        (
            "办理期限换算成小时是多少？",
            "办理期限为 30 个工作日。",
            "insufficient_calculation_evidence",
        ),
        # Missing base value in source
        (
            "备用油箱的容量扩大 20% 是多少升？",
            "循环水箱的容量为 80 升。",
            "insufficient_calculation_evidence",
        ),
    ],
)
@pytest.mark.asyncio
async def test_fail_closed_refusals_emit_no_delta_or_citation(
    question, quote, expected_reason
):
    events, generator = await _run_multi_chunk(question, [("c1", quote, "规则")])
    assert events[-1].event == "answer.refused"
    assert events[-1].data.reason == expected_reason
    assert generator.calls == []
    retrieved = next(e for e in events if e.event == "retrieval.completed")
    assert retrieved.data.source_evidence == []
    assert not any(e.event in {"answer.delta", "citation.ready"} for e in events)


def test_prose_question_not_hijacked_by_unrelated_table():
    """A non-table prose question must not be classified as table_agg when table is unrelated."""
    unrelated = _make_source(
        TABLE_CHUNK_1 + "\n\n储物柜最多可存放物品 48 小时。",
        heading="综合说明",
    )
    assert arithmetic_kind("储物柜最多可存放物品多久？", [unrelated]) == ""
    assert derive_calculation("储物柜最多可存放物品多久？", [unrelated]) is None


# ---------------------------------------------------------------------------
# 6. Regression Suite (U-P0-01/02, U-P1-01..07, U-P2-01..04, U-P3-02)
# ---------------------------------------------------------------------------
def test_u_p0_01_allowed_tail_linear_time_no_redos():
    import time

    q = "循环水箱的容量加 1 升，" + "个工作日" * 40 + "!"
    start = time.perf_counter()
    kind = arithmetic_kind(q)
    elapsed_ms = (time.perf_counter() - start) * 1000
    assert elapsed_ms < 50.0, f"ReDoS regression: took {elapsed_ms:.1f} ms"
    assert kind in {"chain", "unsupported"}


def test_u_p0_02_bounded_operands_and_no_overflow():
    src = _make_source("循环水箱的容量为 80 升。", heading="参数")
    huge_q = "循环水箱的容量乘以 1" + "0" * 1000000 + " 是多少升？"
    assert arithmetic_kind(huge_q, [src]) == "unsupported"
    assert derive_calculation(huge_q, [src]) is None

    # Chained large multiplications must fail closed instead of raising Overflow
    chain_q = (
        "循环水箱的容量乘以 999999999999 乘以 999999999999 "
        "乘以 999999999999 乘以 999999999999 乘以 999999999999 是多少升？"
    )
    assert derive_calculation(chain_q, [src]) is None
    assert parse_number("1" + "0" * 1000000) is None
    assert parse_number("1234567890123") is None
    assert parse_number("1.1234567") is None


@pytest.mark.parametrize(
    "question",
    [
        "循环水箱的容量 + 10 升后翻倍是多少升？",
        "循环水箱的容量 × 2 再减半是多少升？",
        "循环水箱的容量 ÷ 2 再翻倍是多少升？",
        "循环水箱的容量翻倍，再打八折是多少升？",
        "循环水箱的容量翻倍，再上调 10 是多少升？",
        "循环水箱的容量翻倍，后下降 10 是多少升？",
        "循环水箱的容量翻倍，增长 10 是多少升？",
        "循环水箱的容量翻倍，提升 10 是多少升？",
        "循环水箱的容量减去其中的 20% 是多少升？",
        "循环水箱的容量增加原来的一半是多少升？",
        "循环水箱的容量加上它的一半是多少升？",
        "循环水箱的容量加 20% × 2 是多少升？",
    ],
)
def test_u_p1_01_operator_residue_and_partitive_guards_fail_closed(question):
    src = _make_source("循环水箱的容量为 80 升。", heading="参数")
    assert derive_calculation(question, [src]) is None
    assert arithmetic_kind(question, [src]) == "unsupported"


def test_u_p1_01_supported_new_ops_先_and_加减_pct():
    src = _make_source("循环水箱的容量为 80 升。", heading="参数")
    calc1 = derive_calculation("循环水箱的容量加 20% 再乘以 2 是多少升？", [src])
    assert calc1 is not None and calc1.text == "192升（80 × (1 + 20%) × 2）"

    calc2 = derive_calculation("循环水箱的容量先加 10，再翻倍是多少升？", [src])
    assert calc2 is not None and calc2.text == "180升（(80 + 10) × 2）"

    calc3 = derive_calculation("循环水箱的容量减 25% 是多少升？", [src])
    assert calc3 is not None and calc3.text == "60升（80 × (1 − 25%)）"

    calc4 = derive_calculation("循环水箱的容量加上 50% 是多少升？", [src])
    assert calc4 is not None and calc4.text == "120升（80 × (1 + 50%)）"

    calc5 = derive_calculation("循环水箱的容量减去 50% 是多少升？", [src])
    assert calc5 is not None and calc5.text == "40升（80 × (1 − 50%)）"


def test_u_p1_02_scientific_notation():
    s_small = _make_source("误差阈值为 1e-5 米。", heading="精度")
    c_mm = derive_calculation("误差阈值换算成毫米是多少？", [s_small])
    assert c_mm is not None and c_mm.text == "0.01毫米（0.00001米 × 1000）"

    c_dbl = derive_calculation("误差阈值翻倍是多少米？", [s_small])
    assert c_dbl is not None and c_dbl.text == "0.00002米（0.00001 × 2）"

    s_large = _make_source("基准距离为 1E+3 米。", heading="距离")
    c_large = derive_calculation("基准距离换算成毫米是多少？", [s_large])
    assert c_large is not None and c_large.text == "1000000毫米（1000米 × 1000）"

    # Out-of-bounds exponents fail closed and never match bare exponent digits
    assert parse_number("1e+999") is None
    assert parse_number("1e+1000") is None
    s_huge = _make_source("基准距离为 1e+1000 米。", heading="距离")
    assert derive_calculation("基准距离换算成毫米是多少？", [s_huge]) is None


@pytest.mark.parametrize("minus", ["−", "－", "–", "—"])
def test_u_p1_03_unicode_minus_signs_preserved(minus):
    src = _make_source(f"误差阈值为 {minus}10 米。", heading="精度")
    calc = derive_calculation("误差阈值翻倍是多少米？", [src])
    assert calc is not None and calc.text == "-20米（-10 × 2）"


def test_u_p1_05_table_aggregation_hardening():
    # 1. No score==0 fallback on single numeric column
    price_tbl = _make_source(
        "| 名称 | 价格（元） |\n| --- | --- |\n| 甲 | 10 |\n| 乙 | 20 |",
        heading="报价单",
    )
    assert derive_calculation("最高温度是多少？", [price_tbl]) is None

    # 2. Thousands commas supported; total/subtotal rows excluded
    commas_tbl = _make_source(
        "| 设施名称 | 额定容量（升） |\n"
        "| --- | --- |\n"
        "| A号水箱 | 1,200 |\n"
        "| B号水箱 | 800 |\n"
        "| 合计 | 2,000 |\n"
        "| Subtotal | 2,000 |",
        heading="水箱清单",
    )
    c_sum = derive_calculation("各水箱的额定容量总和是多少升？", [commas_tbl])
    assert c_sum is not None and c_sum.text == "2000升（1200 + 800）"

    # 3. Unparseable target cell (e.g. 待定) fails closed for sum/avg/max/min
    pending_tbl = _make_source(
        "| 设施名称 | 额定容量（升） |\n"
        "| --- | --- |\n"
        "| A号水箱 | 80 |\n"
        "| B号水箱 | 待定 |",
        heading="水箱清单",
    )
    for q in (
        "各水箱的额定容量总和是多少升？",
        "各水箱的额定容量平均值是多少升？",
        "额定容量最高的是哪一个，是多少升？",
        "额定容量最低的是哪一个，是多少升？",
    ):
        assert derive_calculation(q, [pending_tbl]) is None

    # 4. Unknown trailing unit/currency/percent suffixes rejected (never scalar "")
    for suffix in ("%", "GB", "MB", "TB", "KB", "ms", "s", "美元", "欧元", "USD", "EUR"):
        bad_tbl = _make_source(
            f"| 设施名称 | 指标 |\n"
            f"| --- | --- |\n"
            f"| A项 | 10 {suffix} |\n"
            f"| B项 | 20 {suffix} |",
            heading="指标表",
        )
        assert derive_calculation("各项指标总和是多少？", [bad_tbl]) is None

    # Unknown parenthesized header units also rejected
    gb_hdr_tbl = _make_source(
        "| 节点 | 内存（GB） |\n| --- | --- |\n| A | 16 |\n| B | 32 |",
        heading="配置",
    )
    assert derive_calculation("各节点内存总和是多少？", [gb_hdr_tbl]) is None

    # 5. Multi-column key distinguishes same col-0 name across regions
    multi_key_tbl = _make_source(
        "| 区域 | 设施名称 | 额定容量（升） |\n"
        "| --- | --- | --- |\n"
        "| 华东 | 主水箱 | 80 |\n"
        "| 华南 | 主水箱 | 120 |",
        heading="水箱清单",
    )
    c_multi = derive_calculation("各水箱的额定容量总和是多少升？", [multi_key_tbl])
    assert c_multi is not None and c_multi.text == "200升（80 + 120）"

    # Duplicate key within a single table refuses instead of silently dropping
    dup_tbl = _make_source(
        "| 设施名称 | 额定容量（升） |\n"
        "| --- | --- |\n"
        "| A号水箱 | 80 |\n"
        "| A号水箱 | 120 |",
        heading="水箱清单",
    )
    assert derive_calculation("各水箱的额定容量总和是多少升？", [dup_tbl]) is None

    # Cross-entity tables (A号水箱 vs B号油箱) refuse to combine
    t_water = _make_source(
        "| 设施名称 | 额定容量（升） |\n| --- | --- |\n| A号水箱 | 80 |",
        chunk_id="cw",
        heading="A号水箱",
    )
    t_oil = _make_source(
        "| 设施名称 | 额定容量（升） |\n| --- | --- |\n| B号油箱 | 100 |",
        chunk_id="co",
        heading="B号油箱",
    )
    assert derive_calculation("额定容量总和是多少升？", [t_water, t_oil]) is None
    assert derive_calculation("各水箱的额定容量总和是多少升？", [t_water, t_oil]) is None


def test_u_p1_06_base_and_step_extraction_guards():
    # Negated base assertions rejected
    for quote in (
        "循环水箱的容量不是 80 升。",
        "循环水箱的容量并非 80 升。",
        "循环水箱的容量不等于 80 升。",
        "循环水箱的容量非 80 升。",
        "暂未公布，巡检周期为 7 天。",
    ):
        src = _make_source(quote, heading="参数")
        assert derive_calculation("循环水箱的容量翻倍是多少升？", [src]) is None
        assert derive_calculation("巡检周期翻倍是多少天？", [src]) is None

    # Subject key matched strictly on span, not whole support line
    s_two = _make_source(
        "循环水箱容量为 80 升，备用油箱容量为 20 升。", heading="参数"
    )
    c_two = derive_calculation("循环水箱的容量翻倍是多少升？", [s_two])
    assert c_two is not None and c_two.text == "160升（80 × 2）"

    # Delta/step exclusion works regardless of prefix length
    s_long_delta = _make_source(
        "循环水箱在完成全面大修升级之后增加了 10 升。", heading="参数"
    )
    assert derive_calculation("循环水箱的容量翻倍是多少升？", [s_long_delta]) is None

    # step_name bound strictly to the 每... clause preceding the delta
    s_step = _make_source(
        "标准装水刻度说明见附录。每增加一个备用刻度，增加 10 升。循环水箱的容量为 80 升。",
        heading="参数",
    )
    assert derive_calculation("循环水箱增加一个标准装水刻度是多少升？", [s_step]) is None

    # 为什么 / 为何 excluded from _INQUIRY_RE (no bogus calculation)
    s_cap = _make_source("循环水箱的容量为 80 升。", heading="参数")
    assert derive_calculation("为什么循环水箱的容量要增加 20%？", [s_cap]) is None
    assert derive_calculation("为何循环水箱的容量要增加 20%？", [s_cap]) is None

    # Support matched by line index when a span repeats across lines
    s_repeat = _make_source(
        "只有测试模式下\n循环水箱的容量为 80 升。", heading="参数"
    )
    c_rep = derive_calculation("循环水箱的容量翻倍是多少升？", [s_repeat])
    assert c_rep is not None and c_rep.text == "160升（80 × 2）"
    s_cond_same_line = _make_source(
        "只有测试模式下，循环水箱的容量为 80 升。\n循环水箱的容量为 80 升。",
        heading="参数",
    )
    c_cond = derive_calculation("循环水箱的容量翻倍是多少升？", [s_cond_same_line])
    assert c_cond is not None and c_cond.text == "160升（80 × 2）"


def test_u_p1_07_case_sensitive_si_and_contextual_units():
    # Data size uppercase T / M / G must NOT be converted as t / m / g
    assert derive_calculation(
        "硬盘容量换算成千克是多少？", [_make_source("硬盘容量为 5 T。")]
    ) is None
    assert derive_calculation(
        "带宽换算成厘米是多少？", [_make_source("带宽为 5 M。")]
    ) is None
    assert derive_calculation(
        "硬盘容量换算成千克是多少？", [_make_source("硬盘容量为 5 G。")]
    ) is None

    # Lowercase m/g/t and L/mL work in physical contexts
    c_ml = derive_calculation(
        "容器容量换算成升是多少？", [_make_source("容器容量为 500 mL。")]
    )
    assert c_ml is not None and c_ml.text == "0.5升（500毫升 ÷ 1000）"
    c_l = derive_calculation(
        "容器容量换算成毫升是多少？", [_make_source("容器容量为 5 L。")]
    )
    assert c_l is not None and c_l.text == "5000毫升（5升 × 1000）"

    # Clothing size L must NOT convert as litre
    assert derive_calculation(
        "尺码换算成毫升是多少？", [_make_source("尺码为 5 L。")]
    ) is None

    # Score 分 must NOT convert as minutes; calendar date 日 must NOT convert as days
    assert derive_calculation(
        "成绩换算成小时是多少？", [_make_source("考试成绩为 80 分。")]
    ) is None
    assert derive_calculation(
        "日期换算成小时是多少？", [_make_source("每月 15 日为截止日期。")]
    ) is None
    assert derive_calculation(
        "日期换算成小时是多少？", [_make_source("活动于 5 月 15 日举行。")]
    ) is None


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("两万零十五", Decimal("20015")),
        ("一万零十", Decimal("10010")),
        ("十万十", Decimal("100010")),
        ("1亿", Decimal("100000000")),
        ("一亿", Decimal("100000000")),
        ("一万万", None),
        ("九万万", None),
        ("两万五", None),
        ("一亿五", None),
        ("三千五", None),
    ],
)
def test_u_p2_01_chinese_large_and_ambiguous_numerals(token, expected):
    assert parse_number(token) == expected


def test_u_p2_02_exact_fraction_specials_neg_zero_and_tiny_values():
    for bad in ("NaN", "Infinity", "-Infinity", "sNaN", "inf", "-inf"):
        assert parse_number(bad) is None

    # 80 ÷ 3 × 3 must be exact 80 (no rounding drift, no "约")
    s_cap = _make_source("循环水箱的容量为 80 升。", heading="参数")
    c_exact = derive_calculation("循环水箱的容量除以 3 再乘以 3 是多少升？", [s_cap])
    assert c_exact is not None and c_exact.text == "80升（80 ÷ 3 × 3）"

    # Negative zero normalized to 0
    s_zero = _make_source("误差阈值为 -0 米。", heading="精度")
    c_zero = derive_calculation("误差阈值翻倍是多少米？", [s_zero])
    assert c_zero is not None and c_zero.text == "0米（0 × 2）"

    # Tiny non-zero values never round to "约0"
    s_tiny = _make_source("膜厚为 0.000001 米。", heading="膜厚")
    c_tiny = derive_calculation("膜厚翻倍是多少米？", [s_tiny])
    assert c_tiny is not None and c_tiny.text == "0.000002米（0.000001 × 2）"

    # "约" propagates to max/min and operand strings
    t_frac = _make_source(
        "| 组 | 容量（升） |\n| --- | --- |\n| A | 10 |\n| B | 20 |\n| C | 20 |",
        heading="表",
    )
    c_avg_div = derive_calculation("A比B的容量多多少升？", [t_frac])
    assert c_avg_div is not None and c_avg_div.text == "-10升（10 − 20）"
    s_third = _make_source("循环水箱的容量为 80 升。", heading="参数")
    c_approx = derive_calculation("循环水箱的容量除以 3 再除以 3 是多少升？", [s_third])
    assert c_approx is not None and c_approx.text == "约8.8889升（80 ÷ 3 ÷ 3）"


def test_u_p2_03_unit_priority_identity_signed_pct_procedural_multi_agg_and_conflicts():
    # Known unit before named step (增加 2 个小时)
    s_locker = _make_source("储物柜最多可存放物品 48 小时。", heading="规则")
    c_hrs = derive_calculation("储物柜的存放时间增加 2 个小时是多少小时？", [s_locker])
    assert c_hrs is not None and c_hrs.text == "50小时（48 + 2）"

    # Explicit identity unit conversion (80升 -> 升)
    s_cap = _make_source("循环水箱的容量为 80 升。", heading="参数")
    c_id = derive_calculation("循环水箱的容量换算成升是多少？", [s_cap])
    assert c_id is not None and c_id.text == "80升（80升 × 1）"

    # Signed percentage classified as unsupported (never leaks to LLM)
    assert arithmetic_kind("循环水箱的容量增加 -10% 是多少升？", [s_cap]) == "unsupported"
    assert derive_calculation("循环水箱的容量增加 -10% 是多少升？", [s_cap]) is None

    # Procedural questions & bus routes excluded (not falsely refused as unsupported)
    for q in (
        "如何将循环水箱的容量增加 20%？",
        "循环水箱的容量是否增加 20%？",
        "在哪里可以把循环水箱的容量减少 10%？",
        "去车站需要乘 3 路公交车吗？",
        "为什么循环水箱的容量增加 20%？",
    ):
        assert arithmetic_kind(q, [s_cap]) == ""
        assert derive_calculation(q, [s_cap]) is None

    # >1 table agg keyword returns None
    t1 = _make_source(TABLE_CHUNK_1, chunk_id="t1", heading="表1")
    t2 = _make_source(TABLE_CHUNK_2, chunk_id="t2", heading="表2")
    assert derive_calculation("额定容量最高和最低分别是多少升？", [t1, t2]) is None

    # Dedup keys normalized to canonical units (1米 == 100厘米, 80升 == 80000毫升)
    s_vol_a = _make_source("循环水箱的容量为 80 升。", chunk_id="va", heading="参数")
    s_vol_b = _make_source("循环水箱的容量为 80000 毫升。", chunk_id="vb", heading="参数")
    c_dedup_v = derive_calculation("循环水箱的容量换算成升是多少？", [s_vol_a, s_vol_b])
    assert c_dedup_v is not None and not c_dedup_v.conflict and c_dedup_v.text.startswith("80升")

    s_len_a = _make_source("设备配额为 1 米。", chunk_id="la", heading="配额")
    s_len_b = _make_source("设备配额为 100 厘米。", chunk_id="lb", heading="配额")
    c_dedup_l = derive_calculation("设备配额翻倍是多少米？", [s_len_a, s_len_b])
    assert c_dedup_l is not None and not c_dedup_l.conflict and c_dedup_l.text.startswith("2米")

    # Conflicting steps with varied wording return conflict=True
    s_step_conflict = _make_source(
        "设备配额为 36 米。每增加一个标准批次，增加 4 米。每增加一个标准批次，需加 6 米。",
        heading="配额",
    )
    c_conflict = derive_calculation(
        "设备配额增加一个标准批次后是多少米？", [s_step_conflict]
    )
    assert c_conflict is not None and c_conflict.conflict is True

    # Conflicting bases return conflict=True
    s_base_conflict = _make_source(
        "设备配额为 36 米。设备配额为 42 米。", heading="配额"
    )
    c_bconflict = derive_calculation("设备配额翻倍是多少米？", [s_base_conflict])
    assert c_bconflict is not None and c_bconflict.conflict is True


def test_u_p2_04_ties_back_to_back_tables_count_and_pipes():
    # Tied max / min winners all returned
    t_tie = _make_source(
        "| 设施名称 | 额定容量（升） |\n"
        "| --- | --- |\n"
        "| A号水箱 | 80 |\n"
        "| B号水箱 | 120 |\n"
        "| C号水箱 | 120 |",
        heading="水箱清单",
    )
    c_max = derive_calculation("额定容量最高的是哪一个，是多少升？", [t_tie])
    assert c_max is not None and c_max.text == "B号水箱、C号水箱：120升（对比 80升、120升、120升）"

    # Back-to-back tables with no blank line do not count header/separator as data rows
    t_b2b = _make_source(
        "| 设施名称 | 额定容量（升） |\n"
        "| --- | --- |\n"
        "| A号水箱 | 80 |\n"
        "| 备用名称 | 额定容量（升） |\n"
        "| --- | --- |\n"
        "| B号水箱 | 100 |",
        heading="水箱清单",
    )
    c_cnt_b2b = derive_calculation("水箱清单里一共有几条？", [t_b2b])
    assert c_cnt_b2b is not None and c_cnt_b2b.text == "2条"

    # Empty heading still matches header/subject for count (and rejects unrelated)
    t_no_hdr_match = _make_source(
        "| 员工 | 工号 |\n| --- | --- |\n| 张三 | 101 |",
        heading="",
    )
    assert derive_calculation("水箱清单里一共有几条？", [t_no_hdr_match]) is None

    # Overlapping schemas deduplicate count rows
    t_wide = _make_source(
        "| 设施名称 | 额定容量（升） | 巡检周期（天） |\n"
        "| --- | --- | --- |\n"
        "| A号水箱 | 80 | 7 |\n"
        "| B号水箱 | 120 | 14 |",
        chunk_id="tw",
        heading="水箱清单",
    )
    t_narrow = _make_source(
        "| 设施名称 | 额定容量（升） |\n"
        "| --- | --- |\n"
        "| A号水箱 | 80 |",
        chunk_id="tn",
        heading="水箱清单",
    )
    c_cnt_dedup = derive_calculation("水箱清单里一共有几条？", [t_wide, t_narrow])
    assert c_cnt_dedup is not None and c_cnt_dedup.text == "2条"

    # Escaped pipe and trailing double pipe handled accurately
    t_pipes = _make_source(
        "| 设施名称 | 额定容量（升） | 备注 |\n"
        "| --- | --- | --- |\n"
        "| A\\|主水箱 | 80 ||\n"
        "| B号水箱 | 120 | 正常 |",
        heading="水箱清单",
    )
    c_pipes = derive_calculation("各水箱的额定容量总和是多少升？", [t_pipes])
    assert c_pipes is not None and c_pipes.text == "200升（80 + 120）"


# ---------------------------------------------------------------------------
# 7. Phase 4 Adversarial Re-Review Residual Fixes (R-P1-01..09, R-P2-01..04, R-P3-01)
# ---------------------------------------------------------------------------
def test_r_p1_09_no_quadratic_backtracking_on_whitespace_flood():
    import time

    from qa_assistant.calculation import _PCT_CHANGE_OP, _SIGNED_PCT_RE

    flood_le = "增加" + " " * 4000 + "了" + " " * 4000 + "!"
    flood_pct = "增加 " + " " * 5000 + "10%"
    start = time.perf_counter()
    assert _SIGNED_PCT_RE.search(flood_le) is None
    assert _PCT_CHANGE_OP.search(flood_le) is None
    assert _SIGNED_PCT_RE.search(flood_pct) is None
    assert _PCT_CHANGE_OP.search(flood_pct) is not None
    elapsed_ms = (time.perf_counter() - start) * 1000
    assert elapsed_ms < 20.0, f"Quadratic regex backtracking regression: {elapsed_ms:.1f} ms"


@pytest.mark.parametrize(
    "question",
    [
        "循环水箱的容量＋10升是多少升？",
        "循环水箱的容量－10升是多少升？",
        "循环水箱的容量增加 10％ 再＋5升是多少升？",
        "循环水箱的容量乘以 2 米是多少升？",
        "循环水箱的容量除以 2 升是多少？",
        "循环水箱的容量乘以 2^10 是多少升？",
        "循环水箱的容量乘以 3/4 是多少升？",
        "循环水箱的容量加 1.1234567 升是多少升？",
        "循环水箱的容量乘以 1000,000 是多少升？",
        "循环水箱的容量乘以 10,00 是多少升？",
        "循环水箱的容量加 10 升 abcd 是多少升？",
        "循环水箱的容量加 10 升 mmx 是多少升？",
        "循环水箱的容量加 10 升,000 是多少升？",
        "循环水箱的容量乘以 2abcd 是多少升？",
        "循环水箱的容量乘以 2mmx 是多少升？",
        "循环水箱的容量加 10 升再翻三倍是多少升？",
        "循环水箱的容量翻 3 番是多少升？",
        "循环水箱的容量加 10 升 / 2 是多少升？",
        "循环水箱的容量的根号是多少？",
        "循环水箱的容量开根号是多少？",
        "循环水箱的容量的倒数是多少？",
        "循环水箱的容量翻倍后去掉 10 升是多少升？",
        "循环水箱的容量取整是多少？",
        "循环水箱的容量四舍五入是多少？",
        "循环水箱的容量的绝对值是多少？",
        "循环水箱的容量不是翻倍是多少升？",
        "循环水箱的容量加上 10 升而不是减去 5 升是多少升？",
    ],
)
def test_r_p1_01_silent_arithmetic_bypasses_fail_closed(question):
    src = _make_source("循环水箱的容量为 80 升。", heading="参数")
    assert derive_calculation(question, [src]) is None
    assert arithmetic_kind(question, [src]) == "unsupported"


@pytest.mark.parametrize(
    ("quote", "question"),
    [
        ("面积为 10 m²。", "面积换算成厘米是多少？"),
        ("体积为 10 m³。", "体积换算成厘米是多少？"),
        ("速度为 10 m/s。", "速度换算成厘米是多少？"),
        ("速度为 60 km/h。", "速度换算成米是多少？"),
        ("浓度为 5 g/L。", "浓度换算成毫克是多少？"),
        ("密度为 1000 kg/m³。", "密度换算成克是多少？"),
        ("加速度为 9.8 m/s²。", "加速度换算成厘米是多少？"),
        ("体积为 10 cm³。", "体积换算成毫米是多少？"),
        ("面积为 10 mm²。", "面积换算成厘米是多少？"),
        ("面积为 10 米²。", "面积换算成厘米是多少？"),
        ("体积为 10 厘米³。", "体积换算成毫米是多少？"),
        ("速度为 10 米/秒。", "速度换算成厘米是多少？"),
        ("租金为 3000 元/月。", "租金换算成万元是多少？"),
        ("力矩为 10 m·s。", "力矩换算成厘米是多少？"),
    ],
)
def test_r_p1_02_compound_and_superscript_units_never_truncated(quote, question):
    src = _make_source(quote, heading="规格")
    assert derive_calculation(question, [src]) is None


@pytest.mark.parametrize(
    "quote",
    [
        "误差阈值为 − 10 米。",
        "误差阈值为 － 10 米。",
        "误差阈值为 - 10 米。",
        "误差阈值为 --10 米。",
        "误差阈值为 −−10 米。",
        "误差阈值为 +-10 米。",
    ],
)
def test_r_p1_03_spaced_and_double_minus_never_flip_positive(quote):
    src = _make_source(quote, heading="精度")
    assert derive_calculation("误差阈值翻倍是多少米？", [src]) is None


def test_r_p1_03_table_spaced_and_double_minus_rejected():
    for cell in ("− 10", "- 10", "－ 10", "--10", "−−10"):
        tbl = _make_source(
            f"| 组 | 偏移（米） |\n| --- | --- |\n| A | {cell} |\n| B | 20 |",
            heading="偏移表",
        )
        assert derive_calculation("各组偏移总和是多少米？", [tbl]) is None


def test_r_p1_04_summary_rows_with_qualifiers_and_total_volume_excluded():
    tbl = _make_source(
        "| 设施名称 | 额定容量（升） |\n"
        "| --- | --- |\n"
        "| A号水箱 | 80 |\n"
        "| B号水箱 | 120 |\n"
        "| 合计（含备用） | 200 |\n"
        "| Total (est.) | 200 |\n"
        "| 小计：一区 | 200 |\n"
        "| 总量 | 200 |",
        heading="水箱清单",
    )
    c_sum = derive_calculation("各水箱的额定容量总和是多少升？", [tbl])
    assert c_sum is not None and c_sum.text == "200升（80 + 120）"
    c_cnt = derive_calculation("水箱清单里一共有几条？", [tbl])
    assert c_cnt is not None and c_cnt.text == "2条"


def test_r_p1_05_unknown_parenthesized_headers_and_trailing_tokens_rejected():
    for hdr in (
        "面积（平方米）",
        "面积（m²）",
        "带宽（MB/s）",
        "速度（m/s）",
        "月租（元/月）",
        "备注（非单位）",
    ):
        tbl = _make_source(
            f"| 项 | {hdr} |\n| --- | --- |\n| A | 10 |\n| B | 20 |",
            heading="指标表",
        )
        clean = hdr.split("（", 1)[0]
        assert derive_calculation(f"各项{clean}总和是多少？", [tbl]) is None

    for suffix in ("斤", "两", "平方米", "平米", "m²", "MB/s", "m/s", "元/月"):
        tbl = _make_source(
            f"| 项 | 数值 |\n| --- | --- |\n| A | 10 {suffix} |\n| B | 20 {suffix} |",
            heading="指标表",
        )
        assert derive_calculation("各项数值总和是多少？", [tbl]) is None


@pytest.mark.parametrize(
    "quote",
    [
        "循环水箱的容量不超过 80 升。",
        "循环水箱的容量不能超过 80 升。",
        "循环水箱的容量不可超过 80 升。",
        "循环水箱的容量不含 80 升。",
        "循环水箱的容量不到 80 升。",
        "循环水箱的容量小于 80 升。",
        "循环水箱的容量大于 80 升。",
        "循环水箱的容量禁止 80 升。",
        "循环水箱的容量非标准 80 升。",
        "循环水箱的容量非正式 80 升。",
        "循环水箱的容量调高 10 升。",
        "循环水箱的容量调低 10 升。",
        "循环水箱的容量上调 10 升。",
        "循环水箱的容量下调 10 升。",
        "循环水箱的容量加了 10 升。",
        "循环水箱的容量减了 10 升。",
    ],
)
def test_r_p1_06_expanded_negations_and_delta_verbs_rejected(quote):
    src = _make_source(quote, heading="参数")
    assert derive_calculation("循环水箱的容量翻倍是多少升？", [src]) is None


def test_r_p1_07_named_step_without_hou_extracts_and_detects_conflict():
    s_ok = _make_source(
        "设备配额为 36 米。每增加一个标准批次，增加 4 米。", heading="配额"
    )
    for q in (
        "设备配额增加一个标准批次是多少米？",
        "设备配额增加一个标准批次一共多少米？",
        "设备配额增加一个标准批次总共多少米？",
        "设备配额增加一个标准批次为多少米？",
    ):
        calc = derive_calculation(q, [s_ok])
        assert calc is not None and calc.text == "40米（36 + 4）"

    s_conflict = _make_source(
        "设备配额为 36 米。每增加一个标准批次，增加 4 米。每增加一个标准批次，需加 6 米。",
        heading="配额",
    )
    c_conflict = derive_calculation("设备配额增加一个标准批次是多少米？", [s_conflict])
    assert c_conflict is not None and c_conflict.conflict is True


def test_r_p1_08_anchored_clothing_size_and_score_date_contexts():
    # XLSX must NOT suppress 5 L conversion
    c_xlsx = derive_calculation(
        "XLSX 报表中容器容量换算成毫升是多少？",
        [_make_source("XLSX 报表中容器容量为 5 L。", heading="容器")],
    )
    assert c_xlsx is not None and c_xlsx.text == "5000毫升（5升 × 1000）"

    # Anchored clothing sizes still suppress L
    for size_quote in ("尺码为 5 XL。", "规格为 5 XXL。", "型号为 5 XS。", "码数为 5 XXXL。"):
        assert derive_calculation(
            "规格换算成毫升是多少？", [_make_source(size_quote)]
        ) is None

    # Expanded score / fee / angle / error contexts suppress 分
    for score_quote in (
        "员工考评为 80 分。",
        "评定结果为 80 分。",
        "绩效为 80 分。",
        "客户评价为 80 分。",
        "满意度为 80 分。",
        "手续费为 5 分。",
        "角度为 30 分。",
        "误差为 2 分。",
    ):
        assert derive_calculation(
            "数值换算成小时是多少？", [_make_source(score_quote)]
        ) is None

    # Expanded date contexts suppress 日
    for date_quote in (
        "第 3 日汇报。",
        "本周开会时间为 5 日。",
        "活动持续 5 日。",
        "会议定于 5 日。",
    ):
        assert derive_calculation(
            "时间换算成小时是多少？", [_make_source(date_quote)]
        ) is None


def test_r_p2_01_glued_ascii_units_supported_and_invalid_rejected():
    for quote, q, expected in [
        ("基准距离为 1.2e3m。", "基准距离换算成千米是多少？", "1.2千米（1200米 ÷ 1000）"),
        ("误差为 1e5mm。", "误差换算成米是多少？", "100米（100000毫米 ÷ 1000）"),
        ("容器容量为 2.5L。", "容器容量换算成毫升是多少？", "2500毫升（2.5升 × 1000）"),
        ("水深为 80m。", "水深换算成厘米是多少？", "8000厘米（80米 × 100）"),
    ]:
        calc = derive_calculation(q, [_make_source(quote)])
        assert calc is not None and calc.text == expected

    for bad_quote in (
        "version 2e3",
        "距离为 1.2e3x。",
        "延迟为 50ms。",
        "面积为 10m²。",
        "速度为 10m/s。",
    ):
        assert derive_calculation(
            "换算成毫米是多少？", [_make_source(bad_quote)]
        ) is None


def test_r_p2_02_fullwidth_signed_pct_word_neg_div_neg_zero_and_procedural_priority():
    src = _make_source("循环水箱的容量为 80 升。", heading="参数")
    for bad_q in (
        "循环水箱的容量增加 －10％ 是多少升？",
        "循环水箱的容量增加 ＋10％ 是多少升？",
        "循环水箱的容量增加 负 10% 是多少升？",
        "循环水箱的容量增加 负10% 是多少升？",
        "循环水箱的容量增加 负 10 升是多少升？",
        "循环水箱的容量增加百分之 -10 是多少升？",
        "循环水箱的容量增加百分之 −10 是多少升？",
        "循环水箱的容量增加百分之负十是多少升？",
        "循环水箱的容量除以 -0 是多少升？",
        "循环水箱的容量除以 +0.0 是多少升？",
        "循环水箱的容量除以 -0.00 是多少升？",
        "循环水箱的容量除以 −0 是多少升？",
    ):
        assert arithmetic_kind(bad_q, [src]) == "unsupported"
        assert derive_calculation(bad_q, [src]) is None

    # Valid dividing by 0.5 must NOT be misclassified as division by zero
    c_half = derive_calculation("循环水箱的容量除以 0.5 是多少升？", [src])
    assert c_half is not None and c_half.text == "160升（80 ÷ 0.5）"

    # Procedural cues take precedence even when 多少 appears in question
    for proc_q in (
        "为什么循环水箱的容量增加 20% 后是多少升？",
        "为何循环水箱的容量增加 20% 后是多少升？",
        "如何把循环水箱的容量增加 20% 到多少升？",
        "怎么将循环水箱的容量增加 20% 后算出多少升？",
        "循环水箱的容量是否增加 20% 后是多少升？",
    ):
        assert arithmetic_kind(proc_q, [src]) == ""
        assert derive_calculation(proc_q, [src]) is None


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("零", Decimal("0")),
        ("零零", Decimal("0")),
        ("一百零", None),
        ("一千零", None),
        ("两万零", None),
        ("两万零零", None),
        ("一亿零", None),
        ("一百零十", None),
        ("一千零一百", None),
        ("一百零一十", None),
        ("零十", None),
        ("零五", None),
        ("一千零一十", Decimal("1010")),
        ("一万零十", Decimal("10010")),
        ("两万零十五", Decimal("20015")),
    ],
)
def test_r_p2_03_chinese_numeral_zero_rules(token, expected):
    assert parse_number(token) == expected


def test_r_p2_04_pipe_escaping_single_dash_sep_and_subset_schema_overlap():
    from qa_assistant.calculation import _split_md_row

    assert _split_md_row("| A\\\\|主水箱 | 80 |") == ("A\\", "主水箱", "80")
    assert _split_md_row("x\\|") == ("x|",)
    assert _split_md_row("| A | x\\|") == ("A", "x|")
    assert _split_md_row("| A\\|主水箱 | 80 ||") == ("A|主水箱", "80", "")

    # Single-dash separator table supported
    t_single_dash = _make_source(
        "| 设施名称 | 额定容量（升） |\n"
        "| - | - |\n"
        "| A号水箱 | 80 |\n"
        "| B号水箱 | 120 |",
        heading="水箱清单",
    )
    c_dash = derive_calculation("各水箱的额定容量总和是多少升？", [t_single_dash])
    assert c_dash is not None and c_dash.text == "200升（80 + 120）"

    # Subset-schema key overlap fails closed instead of double-counting A号水箱
    t_narrow = _make_source(
        "| 设施名称 | 额定容量（升） |\n| --- | --- |\n| A号水箱 | 80 |",
        chunk_id="tn",
        heading="水箱清单",
    )
    t_wide = _make_source(
        "| 区域 | 设施名称 | 额定容量（升） |\n"
        "| --- | --- | --- |\n"
        "| 华东 | A号水箱 | 80 |\n"
        "| 华南 | B号水箱 | 120 |",
        chunk_id="tw",
        heading="水箱清单",
    )
    for q in (
        "各水箱的额定容量总和是多少升？",
        "各水箱的额定容量平均值是多少升？",
        "额定容量最高的是哪一个，是多少升？",
        "额定容量最低的是哪一个，是多少升？",
    ):
        assert derive_calculation(q, [t_narrow, t_wide]) is None
        assert derive_calculation(q, [t_wide, t_narrow]) is None


def test_r_p3_01_exact_tiny_terminating_values_not_marked_rounded():
    from fractions import Fraction

    from qa_assistant.calculation import _format_fraction

    assert _format_fraction(Fraction(1, 10**13)) == ("1e-13", False)
    assert _format_fraction(Fraction(-25, 10**15)) == ("-2.5e-14", False)
    assert _format_fraction(Fraction(1, 2**15)) == ("3.0517578125e-5", False)
    assert _format_fraction(Fraction(1, 10**12)) == ("0.000000000001", False)
    assert _format_fraction(Fraction(1, 10**13) + Fraction(1, 10**28))[1] is True

