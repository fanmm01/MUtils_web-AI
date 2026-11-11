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
from qa_contracts.errors import ProviderUnavailable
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


def fixture(responses, *, text="办理时间为15个工作日。申请需要身份证。", trace=None):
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
        question="办理时间和申请材料是什么？",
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
    assert final.answer_mode == "organized"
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
async def test_unknown_selection_corrected_once_without_loading_unknown_id():
    events, generator, reader = await run(
        {
            "selection": '{"selected":[99]}',
            "selection_repair": '{"selected":[1]}',
            "organization": json.dumps({"points": [point("申请需要身份证。")]}),
        }
    )
    assert len(generator.calls) == 3 and events[-1].data.answer.answer_mode == "organized"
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
    }, text=text)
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
