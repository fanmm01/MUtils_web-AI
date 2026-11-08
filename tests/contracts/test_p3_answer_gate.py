"""P3 answer/Job wire contracts: new version never rewrites persisted v1."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from qa_contracts.answers import (
    AnswerContext,
    Citation,
    GenerationRequest,
    HistorySegment,
    PinnedAnswerCall,
    PinnedAnswerContext,
    PinnedRequestContext,
    PinnedSearchCall,
    PinnedTurn,
    SearchRequest,
    parse_answer_event,
    validate_answer_event_sequence_v2,
)
from qa_contracts.models import (
    InferenceBinding,
    InferencePolicy,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_contracts.operations import JobEvent, parse_job_event, validate_job_event_sequence_v2
from qa_contracts.selection import ResolvedScope

ROOT = Path(__file__).resolve().parents[2]
V1_FIXTURE = ROOT / "Q&A_Assistant/tests/fixtures/answer-events.schema-v1.jsonl"


def _answer_event(
    name: str, seq: int, *, binding_id: str | None = None,
    scope_id: str | None = None, data: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "schema_version": 2,
        "answer_id": "a1",
        "session_id": "s1",
        "scope_revision": 2,
        "inference_revision": 4,
        "seq": seq,
        "binding_id": binding_id,
        "scope_id": scope_id,
        "event": name,
        "data": data or {},
    }


def _binding() -> dict[str, object]:
    return {"binding_id": "b1", "policy": "local_only", "roles": []}


def _scope() -> dict[str, object]:
    return {
        "scope_id": "scope1", "policy_version": "p2-keyword",
        "targets": [{"kb_id": "kb1", "version_id": "v1"}],
    }


def _citation() -> dict[str, object]:
    return {
        "citation_id": "c1", "chunk_id": "ch1", "kb_id": "kb1", "version_id": "v1",
        "revision_id": "r1", "revision_digest": "sha256:" + "a" * 64,
        "quote": "evidence", "content_hash": "sha256:1",
        "detail_path": "/v1/answers/a1/citations/c1",
    }


def _success_events() -> list[dict[str, object]]:
    return [
        _answer_event("answer.accepted", 1),
        _answer_event("inference.bound", 2, binding_id="b1", data={"binding": _binding()}),
        _answer_event(
            "selection.resolved", 3, binding_id="b1", scope_id="scope1",
            data={"result": {
                "status": "resolved", "mode": "explicit",
                "targets": [{"kb_id": "kb1", "version_id": "v1"}],
            }, "resolved_scope": _scope()},
        ),
        _answer_event(
            "retrieval.completed", 4, binding_id="b1", scope_id="scope1",
            data={"hit_count": 1},
        ),
        _answer_event(
            "citation.ready", 5, binding_id="b1", scope_id="scope1",
            data={"citation": _citation()},
        ),
        _answer_event(
            "answer.delta", 6, binding_id="b1", scope_id="scope1",
            data={"sentence_id": "sentence1", "text": "supported", "citation_ids": ["c1"]},
        ),
        _answer_event(
            "answer.completed", 7, binding_id="b1", scope_id="scope1",
            data={"answer": {
                "answer_id": "a1", "session_id": "s1", "question": "q",
                "status": "completed", "text": "supported", "binding": _binding(),
                "resolved_scope": _scope(), "citations": [_citation()],
            }},
        ),
    ]


def _parse_answer_events(events: list[dict[str, object]]) -> list[object]:
    return [parse_answer_event(event) for event in events]


def _job_event(name: str, seq: int, **extra: object) -> dict[str, object]:
    return {"schema_version": 2, "job_id": "j1", "seq": seq, "event": name, **extra}


def _pinned_request(
    *, access: dict[str, object] | None = None, scope_revision: int = 2,
    inference_revision: int = 4, session_id: str | None = None,
    answer_id: str | None = None, selection: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "session_id": session_id,
        "answer_id": answer_id,
        "principal_id": "p1",
        "scope_revision": scope_revision,
        "inference_revision": inference_revision,
        "effective_selection": {
            "selection": selection or {
                "mode": "explicit",
                "targets": [{"kb_id": "kb1", "version_id": "v1"}],
            },
            "source": "request",
        },
        "effective_inference": {
            "selection": {"policy": "local_only", "profile_id": "profile1"},
            "profile_revision": "profile-rev1",
        },
        "access": access or {
            "principal_id": "p1", "kb_ids": ["kb1"],
            "allowed_policies": ["local_only"], "allowed_profile_ids": ["profile1"],
        },
    }


def _binding_model() -> InferenceBinding:
    identity = ModelIdentity(
        model_id="generator", exact_tag="gen:1", digest="sha256:" + "a" * 64,
        identity_status="resolved", runtime_target_id="runtime1",
    )
    return InferenceBinding(
        binding_id="binding1", policy=InferencePolicy.LOCAL_ONLY,
        roles=[RoleBinding(role=ModelRole.GENERATOR, policy=InferencePolicy.LOCAL_ONLY,
                           identity=identity, runtime_target_id="runtime1")],
    )


def _pinned_answer_context(
    *, scope_revision: int = 2, inference_revision: int = 4,
    principal_id: str = "p1", session_id: str = "s1", answer_id: str = "answer1",
    resolved_scope: dict[str, object] | None = None,
    effective_inference: dict[str, object] | None = None,
    access: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "session_id": session_id, "scope_revision": scope_revision,
        "inference_revision": inference_revision, "principal_id": principal_id,
        "answer_id": answer_id, "resolved_scope": resolved_scope or _scope(),
        "effective_inference": effective_inference or {
            "selection": {"policy": "local_only", "profile_id": "profile1"},
            "profile_revision": "profile-rev1",
        },
        "access": access or _pinned_request()["access"],
        "current_segment_id": "segment1",
    }


def _generation(
    *, generation_id: str = "call1", answer_id: str = "answer1", session_id: str = "s1",
    scope_revision: int = 2, inference_revision: int = 4, binding_id: str = "binding1",
    question: str = "what does the user ask?",
) -> dict[str, object]:
    return {
        "generation_id": generation_id, "answer_id": answer_id, "session_id": session_id,
        "scope_revision": scope_revision, "inference_revision": inference_revision,
        "binding_id": binding_id, "question": question,
        "prompt": "server-assembled prompt",
    }


def test_pinned_call_contracts_bind_access_scope_revisions_and_answer_identity() -> None:
    context = PinnedRequestContext.model_validate(_pinned_request())
    scope = ResolvedScope.model_validate(_scope())
    binding = _binding_model()
    selection = _pinned_request()["effective_selection"]["selection"]
    pinned_search = PinnedSearchCall(
        request=SearchRequest(question="what?", selection=selection),
        context=context, resolved_scope=scope, binding=binding,
    )
    assert pinned_search.context.scope_revision == 2
    with pytest.raises(ValidationError):
        PinnedRequestContext.model_validate(_pinned_request(access={
            "principal_id": "other", "kb_ids": ["kb1"],
        }))
    with pytest.raises(ValidationError):
        PinnedRequestContext.model_validate(_pinned_request(access={
            "principal_id": "p1", "kb_ids": ["kb1"],
            "allowed_policies": [], "allowed_profile_ids": ["profile1"],
        }))
    with pytest.raises(ValidationError):
        PinnedSearchCall(
            request=SearchRequest(question="what?"),
            context=PinnedRequestContext.model_validate(_pinned_request(access={
                "principal_id": "p1", "kb_ids": ["outside"],
                "allowed_policies": ["local_only"], "allowed_profile_ids": ["profile1"],
            })),
            resolved_scope=scope, binding=binding,
        )
    for omitted in ("revision_digest", "content_hash"):
        with pytest.raises(ValidationError):
            Citation.model_validate({
                key: value for key, value in _citation().items() if key != omitted
            })
    with pytest.raises(ValidationError):
        PinnedSearchCall(
            request=SearchRequest(question="what?"),
            context=context.model_copy(update={"session_id": "s1"}),
            resolved_scope=scope, binding=binding,
        )
    with pytest.raises(ValidationError):
        PinnedSearchCall(
            request=SearchRequest(question="what?", inference={"policy": "configured"}),
            context=context, resolved_scope=scope, binding=binding,
        )
    configured_request = PinnedRequestContext.model_validate(
        _pinned_request(
            access={
                "principal_id": "p1", "kb_ids": ["kb1"],
                "allowed_policies": ["local_only", "configured"],
                "allowed_profile_ids": ["profile1"],
            }
        )
        | {"effective_inference": {
            "selection": {"policy": "configured", "profile_id": "profile1"},
            "profile_revision": "profile-rev1",
        }}
    )
    with pytest.raises(ValidationError):
        PinnedSearchCall(
            request=SearchRequest(question="what?"), context=configured_request,
            resolved_scope=scope, binding=binding,
        )
    version_mismatch = PinnedRequestContext.model_validate(_pinned_request(selection={
        "mode": "explicit", "targets": [{"kb_id": "kb1", "version_id": "v2"}],
    }))
    with pytest.raises(ValidationError):
        PinnedSearchCall(
            request=SearchRequest(question="what?"), context=version_mismatch,
            resolved_scope=scope, binding=binding,
        )
    answer_context = PinnedAnswerContext.model_validate(_pinned_answer_context())
    pinned_request = _pinned_request(answer_id="answer1", session_id="s1")
    request = PinnedRequestContext.model_validate(pinned_request)
    call = PinnedAnswerCall(
        generation=GenerationRequest.model_validate(_generation()), context=answer_context,
        request=request, resolved_scope=scope, binding=binding,
    )
    assert call.generation.generation_id != call.generation.answer_id
    assert call.generation.question != call.generation.prompt
    assert call.generation.question == "what does the user ask?"
    bad_calls = [
        {"generation": _generation(question="")},
        {"generation": _generation(answer_id="wrong")},
        {"generation": _generation(session_id="wrong")},
        {"generation": _generation(scope_revision=99)},
        {"generation": _generation(inference_revision=99)},
        {"generation": _generation(binding_id="wrong")},
        {"generation": _generation(generation_id="answer1")},
        {"request": _pinned_request(answer_id="other", session_id="s1")},
        {"context": _pinned_answer_context(scope_revision=99)},
        {"context": _pinned_answer_context(inference_revision=99)},
        {"context": _pinned_answer_context(session_id="other")},
    ]
    base = {
        "generation": _generation(), "context": _pinned_answer_context(),
        "request": pinned_request,
        "resolved_scope": _scope(), "binding": binding.model_dump(mode="json"),
    }
    for patch in bad_calls:
        candidate = {**base, **patch}
        with pytest.raises(ValidationError):
            PinnedAnswerCall.model_validate(candidate)


def test_persisted_v1_answers_and_jobs_are_still_decoded_as_v1() -> None:
    lines = V1_FIXTURE.read_text(encoding="utf-8").splitlines()
    parsed = [parse_answer_event(json.loads(line)) for line in lines]
    assert [event.schema_version for event in parsed] == [1, 1, 1, 1, 1]
    legacy = JobEvent(job_id="j1", seq=1, event="job.accepted")
    assert parse_job_event(legacy.model_dump()).schema_version == 1
    with pytest.raises((ValueError, ValidationError)):
        parse_job_event(_job_event("job.cancel_requested", 1) | {"schema_version": 1})


def test_new_answer_event_carries_required_revisions_and_binding_timing() -> None:
    events = _parse_answer_events(_success_events())
    validate_answer_event_sequence_v2(events, require_terminal=True)
    assert [event.seq for event in events] == list(range(1, 8))
    assert events[0].binding_id is None and events[0].scope_id is None
    assert events[1].scope_id is None and events[2].scope_id == "scope1"
    broken = _success_events()[0]
    del broken["scope_revision"]
    with pytest.raises(ValidationError):
        parse_answer_event(broken)
    broken = _success_events()[0] | {"binding_id": "early"}
    with pytest.raises(ValidationError):
        parse_answer_event(broken)


@pytest.mark.parametrize("case", [
    "citation_late", "binding_drift", "scope_drift", "revision_drift",
    "duplicate_seq", "post_terminal", "incomplete_delta", "wrong_final_answer",
    "uncited_delta", "early_retrieval", "no_terminal", "json_text_drift",
    "json_citation_drift", "citation_out_of_scope",
])
def test_answer_replay_rejects_unsafe_sequences(case: str) -> None:
    events = _success_events()
    if case == "citation_late":
        events[4], events[5] = events[5], events[4]
        events[4]["seq"], events[5]["seq"] = 5, 6
    elif case == "binding_drift":
        events[5]["binding_id"] = "other"
    elif case == "scope_drift":
        events[5]["scope_id"] = "other"
    elif case == "revision_drift":
        events[5]["inference_revision"] = 5
    elif case == "duplicate_seq":
        events[5]["seq"] = 5
    elif case == "post_terminal":
        events.append(_answer_event(
            "answer.delta", 8, binding_id="b1", scope_id="scope1",
            data={"sentence_id": "s2", "text": "extra", "citation_ids": ["c1"]},
        ))
    elif case == "incomplete_delta":
        events[6] = _answer_event(
            "answer.failed", 7, binding_id="b1", scope_id="scope1",
            data={"reason": "support failed", "incomplete": False},
        )
    elif case == "wrong_final_answer":
        events[6]["data"]["answer"]["answer_id"] = "other"
    elif case == "uncited_delta":
        events[5]["data"]["citation_ids"] = ["unready"]
    elif case == "early_retrieval":
        events[2], events[3] = events[3], events[2]
        events[2]["seq"], events[3]["seq"] = 3, 4
    elif case == "no_terminal":
        events.pop()
    elif case == "json_text_drift":
        events[6]["data"]["answer"]["text"] = "not streamed"
    elif case == "json_citation_drift":
        events[6]["data"]["answer"]["citations"][0]["quote"] = "different"
    elif case == "citation_out_of_scope":
        events[4]["data"]["citation"]["kb_id"] = "other"
    with pytest.raises((ValueError, ValidationError)):
        validate_answer_event_sequence_v2(_parse_answer_events(events), require_terminal=True)


def test_unresolved_scope_can_refuse_without_retrieval() -> None:
    events = _success_events()[:2]
    events += [
        _answer_event(
            "selection.resolved", 3, binding_id="b1",
            data={"result": {"status": "no_match", "mode": "auto"}},
        ),
        _answer_event(
            "answer.refused", 4, binding_id="b1", data={"reason": "no_match"},
        ),
    ]
    validate_answer_event_sequence_v2(_parse_answer_events(events), require_terminal=True)


def test_turn_segments_reject_cross_scope_answers_and_allow_only_user_questions() -> None:
    scope = _scope()
    turn = {
        "turn_id": "t1", "answer_id": "a1", "question": "old user question",
        "answer_text": "historical answer", "segment_id": "seg1", "resolved_scope": scope,
        "scope_revision": 2, "inference_revision": 4,
        "effective_inference": {"selection": {"policy": "local_only"}},
    }
    parsed = PinnedTurn.model_validate(turn)
    segment = HistorySegment(
        segment_id="seg1", resolved_scope=parsed.resolved_scope, turns=[parsed]
    )
    assert AnswerContext(segments=[segment], current_segment_id="seg1").segments[0] == segment
    assert PinnedAnswerContext(
        session_id="s1", scope_revision=2, inference_revision=4,
        principal_id="p1", answer_id="a1", resolved_scope=parsed.resolved_scope,
        effective_inference={"selection": {"policy": "local_only"}, "profile_revision": "r1"},
        access={"principal_id": "p1", "kb_ids": ["kb1"], "allowed_policies": ["local_only"]},
        current_segment_id="seg1", turns=[parsed], carry_user_questions=["still allowed?"],
    ).carry_user_questions == ["still allowed?"]
    with pytest.raises(ValidationError):
        PinnedAnswerContext(
            session_id="s1", scope_revision=2, inference_revision=4,
            principal_id="p1", answer_id="a1", resolved_scope=parsed.resolved_scope,
            effective_inference={"selection": {"policy": "local_only"}, "profile_revision": "r1"},
            access={"principal_id": "other", "kb_ids": ["kb1"]},
            current_segment_id="seg1", turns=[parsed],
        )
    with pytest.raises(ValidationError):
        PinnedAnswerContext(
            session_id="s1", scope_revision=2, inference_revision=4,
            principal_id="p1", answer_id="a1", resolved_scope=parsed.resolved_scope,
            effective_inference={"selection": {"policy": "local_only"}, "profile_revision": "r1"},
            access={"principal_id": "p1", "kb_ids": ["kb-other"]},
            current_segment_id="seg1", turns=[parsed],
        )
    with pytest.raises(ValidationError):
        PinnedAnswerContext(
            session_id="s1", scope_revision=2, inference_revision=4,
            principal_id="p1", resolved_scope=parsed.resolved_scope,
            effective_inference={"selection": {"policy": "local_only"}},
            access={"principal_id": "p1", "kb_ids": ["kb1"]},
            current_segment_id="seg1", turns=[parsed],
        )
    with pytest.raises(ValidationError):
        HistorySegment(segment_id="seg2", resolved_scope=parsed.resolved_scope, turns=[parsed])
    with pytest.raises(ValidationError):
        PinnedAnswerContext(
            session_id="s1", scope_revision=2, inference_revision=4,
            resolved_scope=parsed.resolved_scope, current_segment_id="seg2", turns=[parsed],
        )
    with pytest.raises(ValidationError):
        AnswerContext(segments=[segment], current_segment_id="missing")


def test_job_v2_unknown_cancel_stays_nonterminal_until_verified_reconciliation() -> None:
    events = [
        parse_job_event(_job_event("job.accepted", 1)),
        parse_job_event(_job_event("job.progress", 2, bytes_downloaded=64)),
        parse_job_event(_job_event("job.cancel_requested", 3)),
        parse_job_event(_job_event("job.outcome_unknown", 4, diagnostic="reconcile pending")),
    ]
    validate_job_event_sequence_v2(events)
    with pytest.raises(ValueError, match="terminal"):
        validate_job_event_sequence_v2(events, require_terminal=True)
    validate_job_event_sequence_v2(
        [*events, parse_job_event(_job_event("job.completed", 5))], require_terminal=True
    )
    for raw in [
        _job_event("job.outcome_unknown", 1),
        _job_event("job.completed", 1),
        _job_event("job.accepted", 1, progress=1.1),
    ]:
        with pytest.raises((ValueError, ValidationError)):
            validate_job_event_sequence_v2([parse_job_event(raw)], require_terminal=True)
    with pytest.raises(ValidationError):
        parse_job_event(_job_event("job.outcome_unknown", 1))
    with pytest.raises(ValueError):
        validate_job_event_sequence_v2(
            [*events, parse_job_event(_job_event("job.cancelled", 4))]
        )
    with pytest.raises(ValueError):
        validate_job_event_sequence_v2(
            [*events, parse_job_event(_job_event("job.cancelled", 5)),
             parse_job_event(_job_event("job.completed", 6))]
        )


@pytest.mark.parametrize("event_type", ["answer", "job"])
def test_unknown_event_schema_versions_fail_closed(event_type: str) -> None:
    decode = parse_answer_event if event_type == "answer" else parse_job_event
    sample = _success_events()[0] if event_type == "answer" else _job_event("job.accepted", 1)
    for version in (0, 3, None, True, "2"):
        with pytest.raises((ValueError, ValidationError)):
            decode({**sample, "schema_version": version})