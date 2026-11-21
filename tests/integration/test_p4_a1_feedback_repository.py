"""P4-A1: repository-level negative edges for feedback/issues.

The HTTP tests cover the happy paths; these probe the storage contract directly
so a missing row, a lost CAS or a filtered list cannot pass silently.
"""

from __future__ import annotations

import asyncio

import pytest

from qa_contracts.errors import Conflict, NotFound
from qa_contracts.operations import Feedback, FeedbackSource, Issue, IssueQuery, IssueStatus
from qa_infrastructure.repositories import SQLiteFeedbackRepository
from qa_infrastructure.sqlite import SQLiteStore


async def _repository(store) -> SQLiteFeedbackRepository:
    return SQLiteFeedbackRepository(store)


@pytest.mark.asyncio
async def test_issue_verification_migration_preserves_existing_resolution(tmp_path) -> None:
    store = SQLiteStore(tmp_path / "old-feedback.sqlite3")
    await store.migrate("17")
    await store.open()
    try:
        await store.execute(
            "INSERT INTO issues (issue_id, answer_id, question, status, revision, created_at,"
            " resolution_note) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("issue_old", "answer_old", "q", "resolved", 3, "2026-11-20T00:00:00Z", "reviewed"),
        )
    finally:
        await store.close()
    await store.migrate()
    await store.open()
    try:
        issue = await SQLiteFeedbackRepository(store).get_issue("issue_old")
        assert issue.status == IssueStatus.RESOLVED and issue.revision == 3
        assert issue.resolution_note == "reviewed"
        assert issue.reason == "" and not issue.supplement_verified
    finally:
        await store.close()


def test_missing_feedback_replay_and_missing_issue(store) -> None:
    repository = asyncio.run(_repository(store))

    async def probe() -> None:
        assert await repository.find_feedback("p", "a", "k") is None
        with pytest.raises(NotFound):
            await repository.get_issue("issue_missing")
        current = Issue(issue_id="issue_missing", answer_id="a", question="q", revision=0)
        with pytest.raises(NotFound):
            await repository.update_issue(current, 0)

    asyncio.run(probe())


def test_issue_list_filters_status_and_pages(store) -> None:
    from qa_contracts.base import utc_now

    repository = asyncio.run(_repository(store))

    async def seed() -> None:
        for index in range(3):
            await repository.create_issue(
                Issue(
                    issue_id=f"issue_{index}",
                    answer_id=f"answer_{index}",
                    question="q",
                    revision=0,
                    created_at=utc_now(),
                )
            )
        issue = await repository.get_issue("issue_1")
        await repository.update_issue(
            issue.model_copy(update={"status": IssueStatus.RESOLVED}), issue.revision
        )

    async def probe() -> None:
        open_page = await repository.list_issues(IssueQuery(status=IssueStatus.OPEN, limit=10))
        assert [item.issue_id for item in open_page.items] == ["issue_0", "issue_2"]
        first = await repository.list_issues(IssueQuery(limit=2))
        assert [item.issue_id for item in first.items] == ["issue_0", "issue_1"]
        assert first.next_cursor == "issue_1"
        rest = await repository.list_issues(IssueQuery(limit=2, cursor="issue_1"))
        assert [item.issue_id for item in rest.items] == ["issue_2"]
        assert rest.next_cursor is None

    asyncio.run(seed())
    asyncio.run(probe())


def test_record_feedback_replays_and_conflicts_on_the_same_key(store) -> None:
    from qa_contracts.base import utc_now

    repository = asyncio.run(_repository(store))
    first = Feedback(
        feedback_id="feedback_1",
        answer_id="answer_1",
        principal_id="p",
        rating="dislike",
        comment="c",
        source=FeedbackSource.USER_DISLIKE,
        question="q",
        request_hash="hash-1",
        created_at=utc_now(),
    )

    async def probe() -> None:
        stored = await repository.record_feedback(
            first, idempotency_key="key-1", create_issue=True
        )
        assert stored.feedback_id == "feedback_1"
        replay = await repository.record_feedback(
            first, idempotency_key="key-1", create_issue=True
        )
        assert replay.feedback_id == "feedback_1"
        changed = first.model_copy(
            update={"feedback_id": "feedback_2", "request_hash": "hash-2"}
        )
        with pytest.raises(Conflict):
            await repository.record_feedback(
                changed, idempotency_key="key-1", create_issue=True
            )
        # A like on the same answer never opens an issue.
        like = first.model_copy(
            update={
                "feedback_id": "feedback_3",
                "answer_id": "answer_2",
                "rating": "like",
                "request_hash": "hash-3",
            }
        )
        await repository.record_feedback(like, idempotency_key=None, create_issue=False)
        assert await repository.find_issue_by_answer("answer_2") is None

    asyncio.run(probe())


def test_a_second_dislike_backfills_a_missing_feedback_link(store) -> None:
    """An issue created before provenance existed is repaired by later feedback."""
    from qa_contracts.base import utc_now

    repository = asyncio.run(_repository(store))

    async def seed() -> None:
        await repository.create_issue(
            Issue(
                issue_id="issue_legacy",
                answer_id="answer_1",
                question="q",
                revision=0,
                source=FeedbackSource.USER_DISLIKE,
                feedback_id=None,
                created_at=utc_now(),
            )
        )

    async def probe() -> None:
        issue = await repository.get_issue("issue_legacy")
        assert issue.feedback_id is None
        feedback = Feedback(
            feedback_id="feedback_new",
            answer_id="answer_1",
            principal_id="p",
            rating="dislike",
            question="q",
            request_hash="h",
            created_at=utc_now(),
        )
        await repository.record_feedback(feedback, idempotency_key="k", create_issue=True)
        repaired = await repository.get_issue("issue_legacy")
        assert repaired.feedback_id == "feedback_new"
        assert repaired.revision == 1
        assert len((await repository.list_issues(IssueQuery())).items) == 1

    asyncio.run(seed())
    asyncio.run(probe())
