"""Small-model orchestration: one diagnostic repair, immutable evidence, replay."""

from __future__ import annotations

import asyncio
import hashlib
import json

import pytest

from qa_assistant.calls import ModelCallRunner
from qa_assistant.context import ContextBuilder
from qa_assistant.evidence import EvidenceGuard
from qa_assistant.generation import ParseIssue, parse_points
from qa_assistant.service import QAService
from qa_contracts.answers import (
    CitationMetadata,
    DraftFragment,
    GenerationRequest,
    Hit,
    PinnedAnswerCall,
    PinnedAnswerContext,
    PinnedRequestContext,
    validate_answer_event_sequence_v2,
)
from qa_contracts.errors import ProviderUnavailable, TransientProviderError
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


class Reader:
    def __init__(self, text):
        self.chunk = Chunk(
            chunk_id="real-chunk",
            kb_id="kb",
            version_id="v1",
            revision_id="r1",
            content_hash=hashlib.sha256(text.encode()).hexdigest(),
            text=text,
            ordinal=0,
            locator=Locator(kind=LocatorKind.TEXT_LINES, start_line=1, end_line=2),
        )
        self.reads = []

    async def load_chunks(self, ids, scope, access):
        self.reads.append((list(ids), scope, access))
        return [self.chunk] if ids == [self.chunk.chunk_id] else []

    async def load_revision(self, revision_id, scope, access):
        return Revision(revision_id="r1", document_id="doc", normalized_text=self.chunk.text)

    async def load_citation_metadata(self, revision_id, scope, access):
        revision = await self.load_revision(revision_id, scope, access)
        return CitationMetadata(
            revision_id="r1",
            revision_digest=revision.digest(),
            kb_name="办理",
            document_title="办理指引",
        )


class Counter:
    async def count(self, request, binding):
        return len(request.prompt)


class ScriptedGenerator:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def stream(self, request, binding):
        self.calls.append(request)
        response = self.responses[request.stage]
        if isinstance(response, Exception):
            raise response
        if callable(response):
            response = response(request)
        for text in response if isinstance(response, list) else [response]:
            if isinstance(text, BaseException):
                raise text
            yield DraftFragment(text=text)


def point(text, refs=None, point_id=None):
    item = {"text": text, "citation_ids": refs if refs is not None else ["1"]}
    if point_id:
        item["point_id"] = point_id
    return item


def fixture(
    responses, *, text="办理时间为15个工作日。申请需要身份证。",
    question="办理时间和申请材料是什么？", trace=None,
):
    reader = Reader(text)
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
        generation_id="original-generation",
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
    generator = ScriptedGenerator(responses)
    runner = ModelCallRunner(generator, trace=trace)
    guard = EvidenceGuard(snapshots=reader, support_checker=ConfiguredSupportChecker())
    service = QAService(
        router=object(),
        retriever=object(),
        context_builder=ContextBuilder(token_counter=Counter()),
        evidence_guard=guard,
        evidence_reader=reader,
        generator=generator,
        organized_answers=True,
        context_tokens=16000,
        call_runner=runner,
    )
    hit = Hit(
        **{
            key: getattr(reader.chunk, key)
            for key in (
                "chunk_id",
                "kb_id",
                "version_id",
                "revision_id",
                "content_hash",
                "text",
                "locator",
            )
        },
        score=1.0,
    )
    return service, call, hit, generator, reader


async def run(responses, **kwargs):
    service, call, hit, generator, reader = fixture(responses, **kwargs)
    events = [event async for event in service._answer_call(call, selected_hits=(hit,))]
    validate_answer_event_sequence_v2(events, require_terminal=True)
    return events, generator, reader


@pytest.mark.asyncio
async def test_first_numeric_error_receives_specific_feedback_then_repairs():
    events, generator, reader = await run(
        {
            "selection": '{"selected":[1]}',
            "organization": json.dumps({"points": [point("办理时间为30个工作日。")]}),
            "organization_repair": json.dumps(
                {"repairs": [point("办理时间为15个工作日。", point_id="p1")], "abandoned": []}
            ),
        }
    )
    final = events[-1].data.answer
    assert final.answer_mode == "partial"
    assert "申请材料" in final.coverage_note
    assert "15个工作日" in final.text and "30" not in final.text
    assert [req.stage for req in generator.calls] == [
        "selection",
        "organization",
        "organization_repair",
    ]
    repair = generator.calls[-1]
    assert "numeric_mismatch" in repair.prompt and "30" in repair.prompt and "15" in repair.prompt
    assert len({req.generation_id for req in generator.calls}) == 3
    assert all(
        req.binding_id == "binding" and req.question == final.question for req in generator.calls
    )
    assert all(ids == ["real-chunk"] for ids, _, _ in reader.reads)
    assert all("30" not in event.data.text for event in events if event.event == "answer.delta")
    assert final.citations[0].quote == reader.chunk.text


@pytest.mark.asyncio
async def test_format_reference_and_fact_errors_share_one_repair_and_preserve_valid_siblings():
    first = [
        point("申请需要身份证。"),
        point("办理时间为30个工作日。"),
        {"text": "错误字段", "citation_ids": []},
        point("办理时间为15个工作日。", ["99"]),
    ]
    events, generator, _ = await run(
        {
            "selection": '{"selected":[1]}',
            "organization": "".join(json.dumps(item, ensure_ascii=False) for item in first),
            "organization_repair": json.dumps(
                {
                    "repairs": [point("办理时间为15个工作日。", point_id="p2")],
                    "abandoned": ["p3", "p4"],
                }
            ),
        }
    )
    assert len(generator.calls) == 3
    prompt = generator.calls[-1].prompt
    assert "generator_format_invalid" in prompt
    assert "citation_not_in_selected_evidence" in prompt and "numeric_mismatch" in prompt
    final = events[-1].data.answer
    assert final.answer_mode == "partial"
    assert len(final.answer_points) == 2
    assert final.text == "".join(
        event.data.text for event in events if event.event == "answer.delta"
    )
    assert [item.point_id for item in final.answer_points] == ["p1", "p2"]


@pytest.mark.asyncio
async def test_failed_second_attempt_never_requests_third_and_returns_originals():
    events, generator, _ = await run(
        {
            "selection": '{"selected":[1]}',
            "organization": '{"text":"办理时间为30个工作日。","citation_ids":["1"]}',
            "organization_repair": '{"repairs":[{"point_id":"p1","text":"办理时间为60个工作日。",'
            '"citation_ids":["1"]}],"abandoned":[]}',
        }
    )
    final = events[-1].data.answer
    assert final.answer_mode == "source_only" and final.text == ""
    assert final.source_evidence and len(generator.calls) == 3
    assert not any(event.event == "answer.delta" for event in events)


@pytest.mark.asyncio
async def test_legal_empty_selection_does_not_retry_or_organize():
    events, generator, _ = await run({"selection": '{"selected":[]}'})
    assert len(generator.calls) == 1
    final = events[-1].data.answer
    assert final.answer_mode == "source_only"
    assert not final.source_evidence[0].selected
    assert final.source_evidence[0].citation.quote


@pytest.mark.asyncio
async def test_unique_fact_recovers_when_the_selector_returns_empty():
    events, generator, _ = await run(
        {"selection": '{"selected":[],"evidence":[]}'},
        text="中央 C 的 MIDI 编号是 60。",
        question="中央 C 的 MIDI 编号是什么？",
    )
    answer = events[-1].data.answer
    assert answer.answer_mode == "organized"
    assert "60" in answer.text and answer.citations[0].quote == "中央 C 的 MIDI 编号是 60。"
    assert [request.stage for request in generator.calls] == ["selection"]
    assert [event.event for event in events][-3:] == [
        "citation.ready", "answer.delta", "answer.completed",
    ]


@pytest.mark.asyncio
async def test_sourced_but_unresponsive_number_cannot_stream():
    events, _, _ = await run(
        {
            "selection": '{"selected":[1]}',
            "organization": json.dumps({"points": [point("每八度差 12。")]}),
            "organization_repair": '{"repairs":[],"abandoned":["p1"]}',
        },
        text="中央 C 的 MIDI 编号是 60。每八度差 12。",
        question="中央 C 的 MIDI 编号是什么？",
    )
    assert events[-1].data.answer.answer_mode == "organized"
    assert events[-1].data.answer.text.strip() == "中央 C 的 MIDI 编号是 60。"
    assert not any(
        event.event == "answer.delta" and "12" in event.data.text for event in events
    )


@pytest.mark.parametrize(
    ("question", "text", "expected"),
    [
        ("比中央 C 高一个八度的 MIDI 编号是多少？",
         "- MIDI 编号：C4 = 60，中央 C，每八度差 12", "72（60 + 12）"),
        ("设备配额减少一个标准批次后，还有多少米？",
         "设备配额为 36 米。每减少一个标准批次，需要减去 4 米。", "32米（36 − 4）"),
        ("设备配额扩大百分之三十再减半是多少？",
         "设备配额为 36 米。", "23.4米（36 × (1 + 30%) ÷ 2）"),
        ("设备配额增加一个标准批次再减一米是多少？",
         "设备配额为 36 米。每增加一个标准批次，增加 4 米。", "39米（36 + 4 − 1）"),
    ],
)
@pytest.mark.asyncio
async def test_integers_are_derived_from_cited_source(question, text, expected):
    events, generator, _ = await run({}, text=text, question=question)
    answer = events[-1].data.answer
    assert answer.text.strip() == expected
    assert answer.citations[0].quote == text
    assert generator.calls == []
    assert [event.event for event in events][-3:] == [
        "citation.ready", "answer.delta", "answer.completed",
    ]


@pytest.mark.parametrize(
    ("question", "text", "reason"),
    [
        ("这台设备的采购价格是多少？", "设备配额为 36 米。", "no_evidence"),
        ("设备配额增加一个标准批次后是多少米？",
         "设备配额为 36 米。每增加一个标准批次，增加 4 升。", "insufficient_calculation_evidence"),
        ("设备配额增加一个标准批次后是多少米？",
         "设备配额为 36 米。每增加一个标准批次，增加 4 米。"
         "每增加一个标准批次，增加 6 米。", "conflicting_evidence"),
        ("设备配额的平方根是多少？",
         "设备配额为 36 米。", "unsupported_calculation"),
        ("设备配额除以 0 是多少？",
         "设备配额为 36 米。", "unsupported_calculation"),
    ],
)
@pytest.mark.asyncio
async def test_refusal_never_streams_unrelated_candidates(question, text, reason):
    events, _, _ = await run(
        {"selection": '{"selected":[1]}'}, text=text, question=question
    )
    assert events[-1].event == "answer.refused"
    assert events[-1].data.reason == reason
    retrieved = next(event for event in events if event.event == "retrieval.completed")
    assert retrieved.data.source_evidence == []
    assert not any(event.event in {"answer.delta", "citation.ready"} for event in events)


@pytest.mark.asyncio
async def test_unknown_selection_corrected_once_without_loading_unknown_id():
    events, generator, reader = await run(
        {
            "selection": '{"selected":[99]}',
            "selection_repair": '{"selected":[1]}',
            "organization": json.dumps({"points": [point("申请需要身份证。")]}),
        }
    )
    assert len(generator.calls) == 3 and events[-1].data.answer.answer_mode == "partial"
    assert "99" in generator.calls[1].prompt
    assert all(ids == ["real-chunk"] for ids, _, _ in reader.reads)


@pytest.mark.asyncio
async def test_duplicate_repair_does_not_reemit_accepted_point():
    events, generator, _ = await run(
        {
            "selection": '{"selected":[1]}',
            "organization": json.dumps(
                {"points": [point("申请需要身份证。"), point("办理需30个工作日。")]}
            ),
            "organization_repair": json.dumps(
                {
                    "repairs": [
                        point("申请需要身份证。", point_id="p1"),
                        point("申请需要身份证。", point_id="p2"),
                    ],
                    "abandoned": [],
                }
            ),
        }
    )
    deltas = [event for event in events if event.event == "answer.delta"]
    assert len(deltas) == 1 and len(generator.calls) == 3
    assert events[-1].data.answer.answer_mode == "partial"


@pytest.mark.asyncio
async def test_similar_but_distinct_verified_initial_points_are_not_dropped():
    text = "办理服务A需要15个工作日。办理服务B需要15个工作日。"
    events, generator, _ = await run({
        "selection": '{"selected":[1]}',
        "organization": json.dumps({"points": [
            point("办理服务A需要15个工作日。"), point("办理服务B需要15个工作日。"),
        ]}),
        }, text=text, question="办理服务A和办理服务B分别要多久？")
    assert len(events[-1].data.answer.answer_points) == 2
    assert len(generator.calls) == 2


@pytest.mark.asyncio
async def test_provenance_failure_never_calls_model():
    service, call, hit, generator, _ = fixture({})
    bad_hit = hit.model_copy(update={"content_hash": "wrong"})
    events = [event async for event in service._answer_call(call, selected_hits=(bad_hit,))]
    assert events[-1].event == "answer.failed" and not generator.calls


@pytest.mark.asyncio
async def test_provider_failure_does_not_become_repair():
    events, generator, _ = await run(
        {
            "selection": '{"selected":[1]}',
            "organization": ProviderUnavailable("interrupted"),
        }
    )
    assert events[-1].event == "answer.failed" and len(generator.calls) == 2
    assert events[-1].data.answer.source_evidence


@pytest.mark.asyncio
async def test_retry_discards_incomplete_private_selector_output(monkeypatch):
    monkeypatch.setattr("qa_assistant.calls._RETRY_DELAYS", (0.0, 0.0))
    failure = TransientProviderError("connection lost")
    selections = iter([['{"selected":', failure], [failure], '{"selected":[1]}'])
    events, generator, _ = await run(
        {
            "selection": lambda _: next(selections),
            "organization": json.dumps({"points": [point("办理时间为15个工作日。")]}),
        },
        question="办理时间是多久？",
    )
    assert events[-1].event == "answer.completed"
    assert [event.event for event in events].count("answer.delta") == 1
    attempts = generator.calls[:3]
    assert [req.stage for req in attempts] == ["selection"] * 3
    assert len({req.generation_id for req in attempts}) == 3
    assert len({(req.binding_id, req.prompt, req.attempt) for req in attempts}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "terminal"),
    [("办理时间是多久？", "answer.completed"), ("办理费用是多少？", "answer.failed")],
)
async def test_selector_exhaustion_uses_verified_direct_answer(monkeypatch, question, terminal):
    monkeypatch.setattr("qa_assistant.calls._RETRY_DELAYS", (0.0, 0.0))
    events, generator, _ = await run(
        {"selection": TransientProviderError("unavailable")}, question=question,
    )
    assert events[-1].event == terminal
    assert [req.stage for req in generator.calls] == ["selection"] * 3
    final = events[-1].data.answer
    if terminal == "answer.completed":
        assert "15个工作日" in final.text and final.citations
    else:
        assert final.error_code == "PROVIDER_UNAVAILABLE"
        assert not final.text and not final.source_evidence


@pytest.mark.asyncio
async def test_interrupted_stream_keeps_verified_prefix_without_replaying(monkeypatch):
    monkeypatch.setattr("qa_assistant.calls._RETRY_DELAYS", (0.0, 0.0))
    events, generator, _ = await run({
        "selection": '{"selected":[1]}',
        "organization": [
            '{"points": [' + json.dumps(point("申请需要身份证。")),
            TransientProviderError("connection lost"),
        ],
    })
    assert [req.stage for req in generator.calls] == ["selection", "organization"]
    assert events[-1].event == "answer.failed" and events[-1].data.incomplete
    assert events[-1].data.answer.text == "申请需要身份证。\n"
    assert [event.event for event in events].count("answer.delta") == 1
    assert [event.event for event in events].count("citation.ready") == 1


@pytest.mark.asyncio
async def test_cancel_during_repair_keeps_verified_prefix_and_one_terminal():
    service, call, hit, generator, _ = fixture(
        {
            "selection": '{"selected":[1]}',
            "organization": json.dumps(
                {"points": [point("申请需要身份证。"), point("办理时间为30天。")]}
            ),
            "organization_repair": [asyncio.CancelledError()],
        }
    )
    events = []
    with pytest.raises(asyncio.CancelledError):
        async for event in service._answer_call(call, selected_hits=(hit,)):
            events.append(event)
    validate_answer_event_sequence_v2(events, require_terminal=True)
    assert events[-1].event == "answer.cancelled"
    assert events[-1].data.incomplete
    final = events[-1].data.answer
    assert final.text == "申请需要身份证。\n" and len(final.answer_points) == 1
    assert final.source_evidence and len(generator.calls) == 3


def test_parser_preserves_valid_invalid_valid_and_damaged_tail():
    raw = json.dumps(point("first")) + '{"text":"bad","citation_ids":[]}'
    raw += json.dumps(point("last")) + '{"text":"unfinished'
    rows, _ = parse_points(raw)
    assert [row.text for row in rows if not isinstance(row, ParseIssue)] == ["first", "last"]
    assert sum(isinstance(row, ParseIssue) for row in rows) == 2


@pytest.mark.asyncio
async def test_matching_faq_excerpt_skips_generator_and_emits_verified_sequence():
    heading = "Q12. 如何领取门票？"
    body = "请在服务台出示预约码。"
    service, call, hit, generator, _ = fixture(
        {}, text=body, question="如何领取门票？"
    )
    locator = Locator(
        kind=LocatorKind.MARKDOWN_LINES, heading=heading, start_line=4, end_line=4
    )
    service._evidence_reader.chunk = service._evidence_reader.chunk.model_copy(
        update={"locator": locator}
    )
    hit = hit.model_copy(update={"locator": locator})
    events = [event async for event in service._answer_call(call, selected_hits=(hit,))]
    validate_answer_event_sequence_v2(events, require_terminal=True)
    names = [event.event for event in events]
    assert names.index("citation.ready") < names.index("answer.delta")
    assert names.index("answer.delta") < names.index("answer.completed")
    assert generator.calls == []
    final = events[-1].data.answer
    assert final.text == body + "\n"
    selected = [source for source in final.source_evidence if source.selected]
    assert len(selected) == 1
    assert selected[0].selection_reason == "verbatim_answer"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunk3_text", "expected_event", "expected_value"),
    [
        (
            "| 设施名称 | 额定容量（升） |\n| --- | --- |\n| C号水箱 | 100 |",
            "answer.completed",
            "300升（80 + 120 + 100）",
        ),
        (
            "| 设施名称 | 额定容量（升） |\n| --- | --- |\n| A号水箱 | 999 |",
            "answer.refused",
            "conflicting_evidence",
        ),
    ],
)
async def test_u_p1_04_calculation_runs_before_context_budget_truncation(
    chunk3_text, expected_event, expected_value
):
    """3-chunk calculation and conflict detection must not lose chunk 3 to budget truncation."""

    class _ThreeChunkReader:
        def __init__(self, chunks):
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
                kb_name="水箱手册",
                document_title=f"手册-{revision_id}",
            )

    class _RejectChunk3Counter:
        async def count(self, request, binding):
            # Inflate token count whenever chunk 3's marker text appears in the prompt
            if "C号水箱" in request.prompt or "999" in request.prompt:
                return 999_999
            return len(request.prompt)

    chunks_spec = [
        ("t1", "| 设施名称 | 额定容量（升） |\n| --- | --- |\n| A号水箱 | 80 |", "表1"),
        ("t2", "| 设施名称 | 额定容量（升） |\n| --- | --- |\n| B号水箱 | 120 |", "表2"),
        ("t3", chunk3_text, "表3"),
    ]
    chunks, hits = [], []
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

    reader = _ThreeChunkReader(chunks)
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
        question="各水箱的额定容量总和是多少升？",
        prompt="pending",
    )
    call = PinnedAnswerCall(
        generation=generation,
        context=context,
        request=request,
        resolved_scope=scope,
        binding=binding,
    )
    generator = ScriptedGenerator({})
    service = QAService(
        router=object(),
        retriever=object(),
        context_builder=ContextBuilder(token_counter=_RejectChunk3Counter()),
        evidence_guard=EvidenceGuard(snapshots=reader, support_checker=ConfiguredSupportChecker()),
        evidence_reader=reader,
        generator=generator,
        organized_answers=True,
        context_tokens=16000,
        call_runner=ModelCallRunner(generator),
    )
    events = [event async for event in service._answer_call(call, selected_hits=tuple(hits))]
    validate_answer_event_sequence_v2(events, require_terminal=True)
    assert events[-1].event == expected_event
    assert generator.calls == []
    if expected_event == "answer.completed":
        assert events[-1].data.answer.text.strip() == expected_value
        assert {c.chunk_id for c in events[-1].data.answer.citations} == {"t1", "t2", "t3"}
    else:
        assert events[-1].data.reason == expected_value
        assert not any(e.event in {"answer.delta", "citation.ready"} for e in events)
