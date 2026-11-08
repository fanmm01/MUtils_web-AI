"""P4 Contract Gate: feedback -> issue -> retest closure, authorization and CAS.

These tests import only ``qa_contracts`` and the schema artifacts. They freeze
the state machine and the negative cases that every implementation must honour;
provider behaviour is verified in ``tests/integration/test_p4_feedback.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from qa_contracts.operations import (
    ISSUE_STATUS_TRANSITIONS,
    Feedback,
    FeedbackInput,
    FeedbackSource,
    Issue,
    IssueResolution,
    IssueStatus,
    RetestRequest,
    assert_issue_transition,
)
from tests.contracts.fixtures import load_fixture

ROOT = Path(__file__).resolve().parents[2]
OPENAPI = ROOT / "docs" / "openapi.json"


def _issue(**changes: object) -> Issue:
    payload: dict[str, object] = {
        "issue_id": "issue_1",
        "answer_id": "answer_1",
        "question": "q",
        "revision": 0,
    }
    payload.update(changes)
    return Issue.model_validate(payload)


def test_feedback_input_is_additive_and_strict() -> None:
    fixture = load_fixture("feedback_dislike.json")
    parsed = FeedbackInput.model_validate(fixture["body"])
    assert parsed.idempotency_key == "feedback-key-1"
    # A legacy body with only rating/comment still validates.
    assert FeedbackInput.model_validate({"rating": "like"}).idempotency_key is None
    with pytest.raises(ValidationError):
        FeedbackInput.model_validate({"rating": "like", "answer_id": "smuggled"})
    with pytest.raises(ValidationError):
        FeedbackInput.model_validate({"rating": "maybe"})


def test_feedback_records_immutable_provenance() -> None:
    feedback = Feedback(
        feedback_id="feedback_1",
        answer_id="answer_1",
        principal_id="p",
        rating="dislike",
        source=FeedbackSource.USER_DISLIKE,
        answer_revision_id="rev_1",
        question="q",
    )
    dumped = feedback.model_dump(mode="json")
    assert dumped["source"] == "user_dislike"
    assert dumped["answer_revision_id"] == "rev_1"
    assert FeedbackSource.REFUSED_ANSWER.value == "refused_answer"


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (IssueStatus.OPEN, IssueStatus.LINKED),
        (IssueStatus.OPEN, IssueStatus.RESOLVED),
        (IssueStatus.LINKED, IssueStatus.RESOLVED),
        (IssueStatus.LINKED, IssueStatus.OPEN),
        (IssueStatus.RESOLVED, IssueStatus.OPEN),
    ],
)
def test_frozen_issue_transitions_are_allowed(current: IssueStatus, target: IssueStatus) -> None:
    assert_issue_transition(current, target)
    assert target in ISSUE_STATUS_TRANSITIONS[current]


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (IssueStatus.RESOLVED, IssueStatus.LINKED),
    ],
)
def test_resolved_cannot_skip_back_to_linked(current: IssueStatus, target: IssueStatus) -> None:
    with pytest.raises(ValueError, match="cannot become"):
        assert_issue_transition(current, target)


def test_issue_revision_is_the_cas_token_and_never_negative() -> None:
    issue = _issue()
    assert issue.revision == 0
    with pytest.raises(ValidationError):
        _issue(revision=-1)
    resolution = IssueResolution.model_validate(load_fixture("issue_resolution.json")["body"])
    assert resolution.expected_revision == 1
    assert resolution.retest_answer_id == "answer_2"
    # Legacy body (status/note only) stays valid.
    assert IssueResolution.model_validate({"status": "resolved"}).expected_revision is None


def test_retest_request_is_additive_and_cannot_carry_an_answer() -> None:
    fixture = load_fixture("issue_retest.json")
    parsed = RetestRequest.model_validate(fixture["body"])
    assert parsed.expected_issue_revision == 1
    assert RetestRequest.model_validate({}).expected_issue_revision is None
    with pytest.raises(ValidationError):
        RetestRequest.model_validate({"answer_id": "forged"})


def test_issue_response_exposes_audit_fields() -> None:
    fields = set(Issue.model_fields)
    for required in (
        "source",
        "feedback_id",
        "assigned_principal_id",
        "resolution_note",
        "resolved_by",
        "resolved_at",
        "retest_answer_id",
        "retest_requested_at",
    ):
        assert required in fields, required


def test_openapi_exposes_the_feedback_closure_without_test_backdoors() -> None:
    schema = json.loads(OPENAPI.read_text(encoding="utf-8"))
    paths = schema["paths"]
    assert "/v1/answers/{answer_id}/feedback" in paths
    assert "/v1/issues" in paths
    assert "/v1/issues/{issue_id}" in paths
    assert "/v1/issues/{issue_id}/retest" in paths
    # No admin-only report API is introduced for evaluation data.
    assert not any("evaluation" in path.lower() for path in paths)


def test_issue_status_enum_is_stable() -> None:
    assert {status.value for status in IssueStatus} == {"open", "linked", "resolved"}
    assert set(ISSUE_STATUS_TRANSITIONS) == set(IssueStatus)
