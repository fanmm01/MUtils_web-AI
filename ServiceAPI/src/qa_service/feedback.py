"""Feedback and issue handling for A1; negative feedback never becomes truth."""

from __future__ import annotations

import hashlib
import json
import uuid

from qa_contracts.answers import Answer, AnswerTerminal
from qa_contracts.base import Page, utc_now
from qa_contracts.errors import Conflict, NotFound, PermissionDenied, ValidationFailed
from qa_contracts.operations import (
    AccessScope,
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
        self,
        answer_id: str,
        request: FeedbackInput,
        principal: Principal,
        access: object | None = None,
    ) -> Feedback:
        if not isinstance(principal, Principal):
            raise PermissionDenied("submit feedback")
        answer = None
        if self._conversations is not None:
            # A revoked answer must not keep echoing its question through the
            # feedback row; the current grant is applied to this read (§3.2.6).
            answer = await self._conversations.get_answer(answer_id, principal, access)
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

    async def _issue_authorized(
        self, issue: Issue, principal: Principal, access: AccessScope
    ) -> bool:
        if not isinstance(access, AccessScope):
            return False
        if self._conversations is None:
            return False
        try:
            await self._conversations.get_answer(issue.answer_id, principal, access)
        except PermissionDenied:
            return False
        except NotFound:
            # Orphaned/synthetic issues without a backing answer row carry no
            # KB scope; require KB management privilege.
            return bool(access.can_manage_kb)
        return True

    async def list(
        self,
        query: IssueQuery,
        principal: Principal,
        access: object | None = None,
    ):
        """Return one authorized issue page; the route owns the frozen response shape."""
        self._require_operator(principal)
        if access is None:
            return await self._repository.list_issues(query)
        if not isinstance(access, AccessScope):
            raise PermissionDenied("manage issues")
        limit = int(getattr(query, "limit", 50))
        batch_limit = min(200, max(limit * 2, 50))
        cursor = getattr(query, "cursor", None)
        authorized: list[Issue] = []
        while len(authorized) <= limit:
            page = await self._repository.list_issues(
                query.model_copy(update={"limit": batch_limit, "cursor": cursor})
            )
            for issue in page.items:
                if await self._issue_authorized(issue, principal, access):
                    authorized.append(issue)
                    if len(authorized) > limit:
                        break
            if len(authorized) > limit or not page.next_cursor:
                break
            cursor = page.next_cursor
        items = authorized[:limit]
        next_cursor = items[-1].issue_id if len(authorized) > limit else None
        return Page(items=items, next_cursor=next_cursor)

    async def issue_stats(
        self,
        query: IssueQuery,
        principal: Principal,
        access: object | None = None,
    ) -> dict:
        self._require_operator(principal)
        if access is None:
            return await self._repository.issue_stats(query)
        if not isinstance(access, AccessScope):
            raise PermissionDenied("manage issues")
        sources: dict[str, int] = {}
        reasons: dict[str, int] = {}
        cursor: str | None = None
        while True:
            page = await self._repository.list_issues(
                query.model_copy(update={"limit": 200, "cursor": cursor})
            )
            for issue in page.items:
                if not await self._issue_authorized(issue, principal, access):
                    continue
                src = issue.source.value
                sources[src] = sources.get(src, 0) + 1
                if issue.source == FeedbackSource.REFUSED_ANSWER and issue.reason:
                    reasons[issue.reason] = reasons.get(issue.reason, 0) + 1
            if not page.next_cursor:
                break
            cursor = page.next_cursor
        return {
            "total": sum(sources.values()),
            "sources": sources,
            "refusal_reasons": reasons,
        }

    async def get(
        self,
        issue_id: str,
        principal: Principal,
        access: object | None = None,
    ) -> Issue:
        self._require_operator(principal)
        issue = await self._repository.get_issue(issue_id)
        if access is not None:
            if not isinstance(access, AccessScope) or not await self._issue_authorized(
                issue, principal, access
            ):
                raise PermissionDenied("read issue")
        return issue

    async def resolve(
        self,
        issue_id: str,
        request: IssueResolution,
        principal: Principal,
        access: object | None = None,
    ) -> Issue:
        self._require_operator(principal)
        issue = await self._repository.get_issue(issue_id)
        if access is not None:
            if not isinstance(access, AccessScope) or not await self._issue_authorized(
                issue, principal, access
            ):
                raise PermissionDenied("manage issues")
        if request.expected_revision is not None and (request.expected_revision != issue.revision):
            raise Conflict(
                f"issue revision {request.expected_revision}",
                f"issue revision {issue.revision}",
            )
        try:
            assert_issue_transition(issue.status, IssueStatus.RESOLVED)
        except ValueError as error:
            raise ValidationFailed([{"field": "status", "reason": str(error)}]) from error
        original = await self._validate_linked_revision(issue, request, principal, access)
        retest_answer_id = self._retest_answer_for(issue, request)
        if request.verify_supplement:
            await self._verify_supplement(original, request, retest_answer_id, principal, access)
        # A resolution must carry evidence: a linked supplemental revision, a
        # proven-successful retest, or an explicit note. A recorded retest id
        # alone is not proof: pending/failed/cancelled/refused answers describe
        # attempts, not verification.
        proven_retest = request.verify_supplement or await self._retest_is_completed(
            retest_answer_id, principal, access
        )
        if not (request.linked_revision_id or proven_retest or request.note.strip()):
            raise ValidationFailed(
                [
                    {
                        "field": "note",
                        "reason": (
                            "a resolution needs a note, a linked revision,"
                            " or a completed retest answer"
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
                    "supplement_verified": request.verify_supplement,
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

    async def _retest_is_completed(
        self,
        retest_answer_id: str | None,
        principal: Principal,
        access: object | None,
    ) -> bool:
        """True only when the recorded retest reached ``completed``.

        The operator keeps a failed/refused retest as audit, but it cannot be
        the sole proof of a fix; a note or linked published revision can still
        explain the resolution.
        """
        if retest_answer_id is None or self._conversations is None:
            return False
        try:
            answer = await self._conversations.get_answer(retest_answer_id, principal, access)
        except NotFound:
            # A recorded id whose answer no longer exists is audit only; it
            # cannot prove the fix. Permission errors still propagate.
            return False
        return answer.status.value == "completed" and getattr(answer, "answer_mode", None) not in {
            "source_only",
            "partial",
            "refused",
        }

    async def _validate_linked_revision(
        self,
        issue: Issue,
        request: IssueResolution,
        principal: Principal,
        access: object | None = None,
    ) -> Answer | None:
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
        answer = await self._conversations.get_answer(issue.answer_id, principal, access)
        snapshot = await self._snapshots.get(request.linked_version_id)
        selected = answer.resolved_scope
        if selected is not None:
            kb_ids = {target.kb_id for target in selected.targets}
        else:
            selection = answer.requested_selection
            kb_ids = {target.kb_id for target in getattr(selection, "targets", [])}
            if not kb_ids:
                # An auto-selection answer constrains the candidates it may use;
                # those are the only KBs the operator could have been searching.
                candidate_kb_ids = getattr(selection, "candidate_kb_ids", None)
                if candidate_kb_ids:
                    kb_ids = set(candidate_kb_ids)
        from qa_contracts.knowledge import SnapshotState

        if snapshot.state != SnapshotState.PUBLISHED:
            raise Conflict("a published snapshot", f"state {snapshot.state.value}")
        granted = set(getattr(access, "kb_ids", []) or [])
        if access is None or snapshot.kb_id not in granted:
            # The original answer's scope narrows where a supplement may come
            # from; it can never widen the caller's *current* grant. Checking
            # the grant first also covers an explicit target outside the grant
            # and an empty AutoSelection with no candidates.
            raise PermissionDenied("link issue to another knowledge base")
        if kb_ids and snapshot.kb_id not in kb_ids:
            raise PermissionDenied("link issue to another knowledge base")
        if not kb_ids:
            # The answer names no original base (a refusal before any scope was
            # pinned, with an auto selection that named no candidates). The
            # operator's grant contains every base, so "inside the grant" proves
            # nothing: linking an arbitrary authorized base would let any KB
            # masquerade as the answer's origin. Require an explicit target
            # instead of silently choosing one.
            raise ValidationFailed(
                [
                    {
                        "field": "linked_version_id",
                        "reason": (
                            "the answer has no pinned knowledge base; link a target"
                            " the answer explicitly selected"
                        ),
                    }
                ]
            )
        # The revision must belong to that published version.
        if request.linked_revision_id not in snapshot.document_revisions.values():
            raise ValidationFailed(
                [
                    {
                        "field": "linked_revision_id",
                        "reason": "revision is not part of the linked published version",
                    }
                ]
            )
        return answer

    async def _verify_supplement(
        self,
        original: Answer | None,
        request: IssueResolution,
        retest_answer_id: str | None,
        principal: Principal,
        access: object | None,
    ) -> None:
        if original is None or not retest_answer_id:
            raise ValidationFailed([{
                "field": "verify_supplement",
                "reason": "a published supplement and a recorded retest are required",
            }])
        if self._conversations is None or self._snapshots is None:
            raise NotFound("snapshot or conversation service")
        retest = await self._conversations.get_answer(retest_answer_id, principal, access)
        if (
            retest.status != AnswerTerminal.COMPLETED
            or retest.answer_mode in {"source_only", "refused"}
            or retest.incomplete
            or retest.unanswered_facets
            or retest.question != original.question
            or not retest.text.strip()
        ):
            raise ValidationFailed([{
                "field": "retest_answer_id",
                "reason": "the retest must answer the original question in full",
            }])
        supplement = next((
            citation for citation in retest.citations
            if citation.version_id == request.linked_version_id
            and citation.revision_id == request.linked_revision_id
            and citation.quote.strip()
        ), None)
        if supplement is None:
            raise ValidationFailed([{
                "field": "linked_revision_id",
                "reason": "the retest must cite the linked published revision",
            }])
        original_targets = original.resolved_scope.targets if original.resolved_scope else []
        matching_target = next(
            (target for target in original_targets if target.kb_id == supplement.kb_id), None
        )
        if matching_target is None:
            return
        old = await self._snapshots.get(matching_target.version_id)
        if old.version_id == supplement.version_id or (
            supplement.revision_id in old.document_revisions.values()
        ):
            raise ValidationFailed([{
                "field": "linked_revision_id",
                "reason": "the supplement must be new to the original snapshot",
            }])

    async def retest(
        self,
        issue_id: str,
        request: RetestRequest,
        principal: Principal,
        access,
        *,
        idempotency_key: str | None = None,
    ):
        self._require_operator(principal)
        issue = await self._repository.get_issue(issue_id)
        if self._conversations is None:
            raise NotFound("conversation service")
        if access is not None and not isinstance(access, AccessScope):
            raise PermissionDenied("manage issues")
        # Authorize against the backing answer BEFORE checking expected_issue_revision
        # so a revoked KB cannot probe the exact issue revision via 409 CONFLICT.
        answer = await self._conversations.get_answer(issue.answer_id, principal, access)
        if request.expected_issue_revision is not None and (
            request.expected_issue_revision != issue.revision
        ):
            raise Conflict(
                f"issue revision {request.expected_issue_revision}",
                f"issue revision {issue.revision}",
            )
        request_hash = self._retest_request_hash(issue, request)
        if idempotency_key:
            # A retried request must return the answer the first attempt
            # recorded, not create a second orphan answer. A changed body under
            # the same key is a conflict.
            replay = await self._idempotency_replay(
                principal, issue_id, idempotency_key, request_hash, access
            )
            if replay is not None:
                return replay
        if issue.supplement_verified:
            raise Conflict("an issue open for verification", "a verified supplement")
        from qa_contracts.answers import SubmitAnswer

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
            if idempotency_key:
                await self._record_retest_key(
                    principal,
                    issue_id,
                    idempotency_key,
                    request_hash,
                    retested.answer_id,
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

    @staticmethod
    def _retest_request_hash(issue: Issue, request: RetestRequest) -> str:
        """The retest body itself; the mutable issue revision is NOT part of it.

        A replay after the first attempt advanced the issue revision is still
        the same request. Concurrency protection comes from the explicit
        ``expected_issue_revision`` CAS, which is checked before this hash.
        """
        payload = json.dumps(
            {
                "issue_id": issue.issue_id,
                "question": issue.question,
                "selection": request.selection.model_dump(mode="json")
                if request.selection is not None
                else None,
                "inference": request.inference.model_dump(mode="json")
                if request.inference is not None
                else None,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    async def _idempotency_replay(
        self,
        principal: Principal,
        issue_id: str,
        key: str,
        request_hash: str,
        access: object | None = None,
    ):
        lookup = getattr(self._repository, "find_retest", None)
        if lookup is None:
            return None
        stored = await lookup(principal.principal_id, issue_id, key)
        if stored is None:
            return None
        if stored["request_hash"] != request_hash:
            raise Conflict(
                f"idempotency key {key} for a different retest",
                "a different revision/selection was recorded for this key",
            )
        answer_id = stored["answer_id"]
        if self._conversations is None:
            raise NotFound("conversation service")
        # The retest answer belongs to the operator's own issue; reading it
        # again re-applies the current grant instead of trusting the stored id.
        return await self._conversations.get_answer(answer_id, principal, access)

    async def _record_retest_key(
        self,
        principal: Principal,
        issue_id: str,
        key: str,
        request_hash: str,
        answer_id: str,
    ) -> None:
        record = getattr(self._repository, "record_retest_key", None)
        if record is not None:
            await record(principal.principal_id, issue_id, key, request_hash, answer_id)
