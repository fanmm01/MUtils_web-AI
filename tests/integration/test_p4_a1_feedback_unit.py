"""Unit edges for the feedback service that HTTP tests cannot reach.

These cover denied principals, missing collaborators and the cancellation
cleanup path of a retest. They use an in-memory fake repository so the failure
paths are deterministic and do not depend on a configured model runtime.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import Any

import pytest

from qa_contracts.errors import Conflict, NotFound, PermissionDenied
from qa_contracts.operations import (
    FeedbackInput,
    Issue,
    IssueQuery,
    IssueResolution,
    IssueStatus,
    Principal,
    RetestRequest,
)
from qa_service.feedback import FeedbackService


def run(awaitable: Awaitable[Any]) -> Any:
    return asyncio.run(awaitable)


class FakeRepository:
    def __init__(self) -> None:
        self.issues: dict[str, Issue] = {}
        self.recorded: list[Any] = []
        self.retests: dict[tuple[str, str, str], dict[str, str]] = {}

    async def find_retest(self, principal_id, issue_id, idempotency_key):
        return self.retests.get((principal_id, issue_id, idempotency_key))

    async def record_retest_key(
        self, principal_id, issue_id, idempotency_key, request_hash, answer_id
    ):
        key = (principal_id, issue_id, idempotency_key)
        if key in self.retests:
            raise Conflict("replayed", "another retest already recorded this key")
        self.retests[key] = {
            "request_hash": request_hash,
            "answer_id": answer_id,
        }

    async def find_feedback(self, principal_id, answer_id, idempotency_key):
        return None

    async def upsert(self, feedback, *, idempotency_key=None):
        self.recorded.append(feedback)
        return feedback

    async def find_issue_by_answer(self, answer_id):
        return next(
            (issue for issue in self.issues.values() if issue.answer_id == answer_id), None
        )

    async def create_issue(self, issue):
        self.issues[issue.issue_id] = issue
        return issue

    async def get_issue(self, issue_id):
        if issue_id not in self.issues:
            raise NotFound("issue")
        return self.issues[issue_id]

    async def update_issue(self, issue, expected):
        current = self.issues[issue.issue_id]
        if current.revision != expected:
            raise Conflict(f"issue revision {expected}", f"issue revision {current.revision}")
        updated = issue.model_copy(update={"revision": expected + 1})
        self.issues[issue.issue_id] = updated
        return updated

    async def record_feedback(self, feedback, *, idempotency_key, create_issue):
        self.recorded.append(feedback)
        if create_issue and await self.find_issue_by_answer(feedback.answer_id) is None:
            await self.create_issue(
                Issue(
                    issue_id="issue_fake",
                    answer_id=feedback.answer_id,
                    question=feedback.question,
                    revision=0,
                )
            )
        return feedback


class FakeConversations:
    def __init__(self, *, accept_error: Exception | None = None) -> None:
        self.accepted: list[str] = []
        self.cancelled: list[str] = []
        self.started: list[str] = []
        self.accept_error = accept_error

    async def get_answer(self, answer_id, principal, access=None):
        # Every answer read now carries the caller's current grant (§3.2.6).
        from qa_contracts.answers import Answer

        return Answer(answer_id=answer_id, session_id="s1", question="q")

    async def accept(self, session_id, request, principal, access):
        if self.accept_error is not None:
            raise self.accept_error
        from qa_contracts.answers import Answer

        answer = Answer(answer_id="answer_retest", session_id=session_id, question=request.question)
        self.accepted.append(answer.answer_id)
        return answer

    async def cancel(self, answer_id, principal):
        self.cancelled.append(answer_id)
        raise RuntimeError("no live executor")

    def start(self, answer_id, access):
        self.started.append(answer_id)


def _issue() -> Issue:
    return Issue(issue_id="issue_1", answer_id="answer_1", question="q", revision=0)


def test_non_principal_cannot_submit_feedback() -> None:
    service = FeedbackService(repository=FakeRepository(), conversations=FakeConversations())
    with pytest.raises(PermissionDenied):
        run(service.submit("answer_1", FeedbackInput(rating="like"), "not-a-principal"))  # type: ignore[arg-type]


def test_viewer_cannot_list_get_or_retest() -> None:
    service = FeedbackService(repository=FakeRepository(), conversations=FakeConversations())
    viewer = Principal(principal_id="viewer")
    for call in (
        lambda: service.list(IssueQuery(), viewer),
        lambda: service.get("issue_1", viewer),
        lambda: service.resolve("issue_1", IssueResolution(), viewer),
        lambda: service.retest("issue_1", RetestRequest(), viewer, None),
    ):
        with pytest.raises(PermissionDenied):
            run(call())


def test_resolution_without_collaborators_cannot_link_a_version() -> None:
    service = FeedbackService(repository=FakeRepository())
    repository = service._repository
    repository.issues["issue_1"] = _issue()
    with pytest.raises(NotFound):
        run(
            service.resolve(
                "issue_1",
                IssueResolution(linked_version_id="v1", linked_revision_id="r1"),
                Principal(principal_id="operator", is_admin=True),
            )
        )


def test_retest_without_conversations_is_not_found() -> None:
    service = FeedbackService(repository=FakeRepository())
    service._repository.issues["issue_1"] = _issue()
    with pytest.raises(NotFound):
        run(
            service.retest(
                "issue_1", RetestRequest(), Principal(principal_id="operator", is_admin=True), None
            )
        )


def test_retest_cancels_the_accepted_answer_when_cas_loses() -> None:
    repository = FakeRepository()
    repository.issues["issue_1"] = _issue()
    conversations = FakeConversations()
    service = FeedbackService(repository=repository, conversations=conversations)

    async def lose_cas(issue, expected):
        repository.issues[issue.issue_id] = repository.issues[issue.issue_id].model_copy(
            update={"revision": expected + 1}
        )
        raise Conflict("issue revision", "issue revision changed")

    repository.update_issue = lose_cas  # type: ignore[method-assign]
    with pytest.raises(Conflict):
        run(
            service.retest(
                "issue_1",
                RetestRequest(expected_issue_revision=0),
                Principal(principal_id="operator", is_admin=True),
                None,
            )
        )
    # The accepted answer was never started, and a failed cancel does not mask
    # the conflict that actually belongs to the caller.
    assert conversations.accepted == ["answer_retest"]
    assert conversations.cancelled == ["answer_retest"]
    assert conversations.started == []


def test_successful_retest_records_the_answer_before_starting() -> None:
    repository = FakeRepository()
    repository.issues["issue_1"] = _issue()
    conversations = FakeConversations()
    service = FeedbackService(repository=repository, conversations=conversations)
    retested = run(
        service.retest(
            "issue_1", RetestRequest(), Principal(principal_id="operator", is_admin=True), None
        )
    )
    assert retested.answer_id == "answer_retest"
    assert repository.issues["issue_1"].retest_answer_id == "answer_retest"
    assert repository.issues["issue_1"].revision == 1
    assert conversations.started == ["answer_retest"]
    assert conversations.cancelled == []


def test_a_retest_replayed_with_the_same_key_returns_the_same_answer() -> None:
    repository = FakeRepository()
    repository.issues["issue_1"] = _issue()
    conversations = FakeConversations()
    service = FeedbackService(repository=repository, conversations=conversations)
    operator = Principal(principal_id="operator", is_admin=True)

    first = run(
        service.retest("issue_1", RetestRequest(), operator, None, idempotency_key="retest-1")
    )
    replay = run(
        service.retest("issue_1", RetestRequest(), operator, None, idempotency_key="retest-1")
    )
    assert replay.answer_id == first.answer_id
    assert conversations.accepted == ["answer_retest"], "a replay must not accept a second answer"


def test_a_retest_key_reused_with_a_different_body_conflicts() -> None:
    repository = FakeRepository()
    repository.issues["issue_1"] = _issue()
    conversations = FakeConversations()
    service = FeedbackService(repository=repository, conversations=conversations)
    operator = Principal(principal_id="operator", is_admin=True)
    from qa_contracts.selection import AutoSelection

    run(service.retest("issue_1", RetestRequest(), operator, None, idempotency_key="retest-1"))
    with pytest.raises(Conflict):
        run(
            service.retest(
                "issue_1",
                RetestRequest(selection=AutoSelection()),
                operator,
                None,
                idempotency_key="retest-1",
            )
        )
    assert conversations.accepted == ["answer_retest"]


def test_a_losing_duplicate_retest_cancels_its_accepted_answer() -> None:
    """Two concurrent requests with one key: the loser must not leave an answer."""
    repository = FakeRepository()
    repository.issues["issue_1"] = _issue()
    conversations = FakeConversations()
    service = FeedbackService(repository=repository, conversations=conversations)
    operator = Principal(principal_id="operator", is_admin=True)

    async def lose_the_key(principal_id, issue_id, key, request_hash, answer_id):
        raise Conflict("duplicate key", "another retest already claimed it")

    repository.record_retest_key = lose_the_key  # type: ignore[method-assign]
    with pytest.raises(Conflict):
        run(service.retest("issue_1", RetestRequest(), operator, None, idempotency_key="race"))
    assert conversations.started == []
    assert conversations.cancelled == ["answer_retest"]


def test_closing_a_resolved_issue_reopens_only_through_a_valid_transition() -> None:
    repository = FakeRepository()
    repository.issues["issue_1"] = _issue().model_copy(
        update={"status": IssueStatus.RESOLVED, "revision": 1}
    )
    service = FeedbackService(repository=repository)
    from qa_contracts.errors import ValidationFailed

    with pytest.raises(ValidationFailed):
        run(
            service.resolve(
                "issue_1",
                IssueResolution(expected_revision=1),
                Principal(principal_id="operator", is_admin=True),
            )
        )
