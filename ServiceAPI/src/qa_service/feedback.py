"""Feedback and issue handling for A1; negative feedback never becomes truth."""

from __future__ import annotations

import hashlib
import json
import uuid

from qa_contracts.base import utc_now
from qa_contracts.errors import Conflict, NotFound, PermissionDenied, ValidationFailed
from qa_contracts.operations import (
    Feedback,
    FeedbackInput,
    FeedbackSource,
    Issue,
    IssueQuery,
    IssueResolution,
    IssueStatus,
    Principal,
    RetestRequest,
    assert_issue_transition,
)


class FeedbackService:
    def __init__(
        self,
        *,
        repository: object,
        conversations: object | None = None,
        snapshots: object | None = None,
    ) -> None:
        self._repository = repository
        self._conversations = conversations
        self._snapshots = snapshots

    @staticmethod
    def _request_hash(request: FeedbackInput) -> str:
        """Bind an idempotency key to the exact rating/comment it was used with."""
        payload = json.dumps(
            {"rating": request.rating, "comment": request.comment},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    async def submit(
        self, answer_id: str, request: FeedbackInput, principal: Principal
    ) -> Feedback:
        if not isinstance(principal, Principal):
            raise PermissionDenied("submit feedback")
        answer = None
        if self._conversations is not None:
            answer = await self._conversations.get_answer(answer_id, principal)
        request_hash = self._request_hash(request)
        source = FeedbackSource.USER_DISLIKE
        answer_revision_id = None
        question = answer.question if answer is not None else ""
        if answer is not None and answer.citations:
            answer_revision_id = answer.citations[0].revision_id
        if answer is not None and answer.status.value == "refused":
            # A refusal has no cited revision; record why the issue exists.
            source = FeedbackSource.REFUSED_ANSWER
        feedback = Feedback(
            feedback_id=f"feedback_{uuid.uuid4().hex}",
            answer_id=answer_id,
            principal_id=principal.principal_id,
            rating=request.rating,
            comment=request.comment,
            source=source,
            answer_revision_id=answer_revision_id,
            question=question,
            request_hash=request_hash,
        )
        return await self._repository.record_feedback(
            feedback,
            idempotency_key=request.idempotency_key,
            create_issue=request.rating == "dislike" and answer is not None,
        )

    @staticmethod
    def _require_operator(principal: Principal) -> None:
        if not isinstance(principal, Principal) or not principal.is_admin:
            raise PermissionDenied("manage issues")

    async def list(self, query: IssueQuery, principal: Principal):
        """Return one issue page; the route owns the frozen response shape."""
        self._require_operator(principal)
        return await self._repository.list_issues(query)

    async def get(self, issue_id: str, principal: Principal) -> Issue:
        self._require_operator(principal)
        return await self._repository.get_issue(issue_id)

    async def resolve(
        self, issue_id: str, request: IssueResolution, principal: Principal
    ) -> Issue:
        self._require_operator(principal)
        issue = await self._repository.get_issue(issue_id)
        if request.expected_revision is not None and (
            request.expected_revision != issue.revision
        ):
            raise Conflict(
                f"issue revision {request.expected_revision}",
                f"issue revision {issue.revision}",
            )
        try:
            assert_issue_transition(issue.status, IssueStatus.RESOLVED)
        except ValueError as error:
            raise ValidationFailed(
                [{"field": "status", "reason": str(error)}]
            ) from error
        await self._validate_linked_revision(issue, request, principal)
        retest_answer_id = self._retest_answer_for(issue, request)
        # A resolution must carry evidence: a linked supplemental revision, a
        # recorded retest, or an explicit note. Closing with nothing at all
        # would turn "resolved" into an unverifiable label.
        if not (
            request.linked_revision_id
            or retest_answer_id
            or request.note.strip()
        ):
            raise ValidationFailed(
                [
                    {
                        "field": "note",
                        "reason": (
                            "a resolution needs a note, a linked revision,"
                            " or a retest answer"
                        ),
                    }
                ]
            )
        now = utc_now()
        return await self._repository.update_issue(
            issue.model_copy(
                update={
                    "status": IssueStatus.RESOLVED,
                    "resolution_note": request.note,
                    "linked_version_id": request.linked_version_id,
                    "linked_revision_id": request.linked_revision_id,
                    "retest_answer_id": retest_answer_id,
                    "resolved_by": principal.principal_id,
                    "resolved_at": now,
                }
            ),
            issue.revision,
        )

    @staticmethod
    def _retest_answer_for(issue: Issue, request: IssueResolution) -> str | None:
        """Keep the recorded retest; never let a resolution invent or erase it."""
        if (
            request.retest_answer_id is not None
            and request.retest_answer_id != issue.retest_answer_id
        ):
            raise ValidationFailed(
                [
                    {
                        "field": "retest_answer_id",
                        "reason": "must be the retest recorded on this issue",
                    }
                ]
            )
        return request.retest_answer_id or issue.retest_answer_id

    async def _validate_linked_revision(
        self, issue: Issue, request: IssueResolution, principal: Principal
    ) -> None:
        """A resolution must link a published revision in the original answer's KB."""
        if request.linked_version_id is None and request.linked_revision_id is None:
            return
        if request.linked_version_id is None or request.linked_revision_id is None:
            raise ValidationFailed(
                [
                    {
                        "field": "linked_version_id",
                        "reason": "both linked version and revision are required",
                    }
                ]
            )
        if self._snapshots is None or self._conversations is None:
            raise NotFound("snapshot or conversation service")
        answer = await self._conversations.get_answer(issue.answer_id, principal)
        snapshot = await self._snapshots.get(request.linked_version_id)
        selected = answer.resolved_scope
        if selected is not None:
            kb_ids = {target.kb_id for target in selected.targets}
        else:
            selection = answer.requested_selection
            kb_ids = {
                target.kb_id for target in getattr(selection, "targets", [])
            }
        from qa_contracts.knowledge import SnapshotState

        if snapshot.state != SnapshotState.PUBLISHED:
            raise Conflict("a published snapshot", f"state {snapshot.state.value}")
        if kb_ids and snapshot.kb_id not in kb_ids:
            raise PermissionDenied("link issue to another knowledge base")
        # A refusal that never resolved a scope (or pinned a KB) has no original
        # KB to protect: the answer references none. Rejecting every link would
        # make the refused-feedback loop (supplement -> publish -> retest ->
        # resolve) impossible, which is the loop this phase exists to deliver.
        # The revision must still belong to the published version above.
        if request.linked_revision_id not in snapshot.document_revisions.values():
            raise ValidationFailed(
                [
                    {
                        "field": "linked_revision_id",
                        "reason": "revision is not part of the linked published version",
                    }
                ]
            )

    async def retest(
        self, issue_id: str, request: RetestRequest, principal: Principal, access
    ):
        self._require_operator(principal)
        issue = await self._repository.get_issue(issue_id)
        if request.expected_issue_revision is not None and (
            request.expected_issue_revision != issue.revision
        ):
            raise Conflict(
                f"issue revision {request.expected_issue_revision}",
                f"issue revision {issue.revision}",
            )
        if self._conversations is None:
            raise NotFound("conversation service")
        from qa_contracts.answers import SubmitAnswer

        answer = await self._conversations.get_answer(issue.answer_id, principal)
        retested = await self._conversations.accept(
            answer.session_id,
            SubmitAnswer(
                question=issue.question,
                selection=request.selection,
                inference=request.inference,
            ),
            principal,
            access,
        )
        # An accepted answer is durable but not running yet. Do not generate it
        # unless the issue still has the revision observed at the start of retest.
        try:
            await self._repository.update_issue(
                issue.model_copy(
                    update={
                        "retest_answer_id": retested.answer_id,
                        "retest_requested_at": utc_now(),
                    }
                ),
                issue.revision,
            )
        except BaseException:
            try:
                await self._conversations.cancel(retested.answer_id, principal)
            except Exception:
                # Not started yet; the executor owns cancellation only if it ran.
                pass
            raise
        self._conversations.start(retested.answer_id, access)
        return retested
