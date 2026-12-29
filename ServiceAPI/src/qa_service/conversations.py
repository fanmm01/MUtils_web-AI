"""Conversation orchestration for A1: durable sessions, answers and search."""

from __future__ import annotations

import asyncio
import re
import traceback
import uuid
from pathlib import Path

from qa_assistant.calls import provider_retry_delay
from qa_assistant.selection_retrieval import SelectedRetrieval
from qa_assistant.service import QAService
from qa_contracts.answers import (
    Answer,
    AnswerTerminal,
    CreateSession,
    GenerationRequest,
    PinnedAnswerContext,
    PinnedRequestContext,
    PinnedTurn,
    SearchRequest,
    SearchResult,
    Session,
    SubmitAnswer,
    Turn,
)
from qa_contracts.errors import (
    Conflict,
    FeatureNotImplemented,
    ModelCapabilityMissing,
    ModelChanged,
    ModelUnavailable,
    NotFound,
    PermissionDenied,
    ProviderUnavailable,
    ResourceGone,
    TransientProviderError,
)
from qa_contracts.models import (
    EffectiveInference,
    InferenceBinding,
    InferenceSelection,
    ModelRole,
    SessionInference,
    UpdateSessionInference,
)
from qa_contracts.operations import AccessScope, Principal
from qa_contracts.selection import (
    EffectiveSelection,
    ExplicitSelection,
    HistoryPolicy,
    KBTarget,
    ResolvedScope,
    RoutingContext,
    SelectionResult,
    SelectionStatus,
    SessionSelection,
    UpdateSessionSelection,
)

_EXPLICIT_REFERENCE = re.compile(
    r"^\s*(?:(?:那|请问|还有|继续)\s*[，,]?\s*)?"
    r"(?:比\s*)?(?:它|前者|后者|最开始|刚才(?:问|说|提)|那个(?:箱子|对象))"
)
_ANSWER_REFERENCE = re.compile(r"你(?:刚才|之前|先前)?(?:提|说|答)|(?:刚才|上一轮)的回答")


class ConversationService:
    """Persistence and policy boundary around the provider-neutral QA core."""

    def __init__(
        self,
        *,
        repository: object,
        qa_service: QAService | None,
        evidence_reader: object | None = None,
        knowledge_repository: object | None = None,
        model_service: object | None = None,
        tasks: dict | None = None,
        access: dict | None = None,
        snapshot_reader: object | None = None,
        citation_resolver: object | None = None,
        keyword_profile: str | None = None,
        retrieval_mode: str = "auto",
        retrieval_fetch_k: int | None = None,
        candidate_pool_k: int = 10,
        trace: object | None = None,
    ) -> None:
        self._repository = repository
        self._qa = qa_service
        self._evidence_reader = evidence_reader
        # Resolving a citation's immutable detail is the evidence guard's job;
        # the revision reader alone cannot produce a CitationDetail.
        self._citation_resolver = citation_resolver
        self._knowledge_repository = knowledge_repository
        self._model_service = model_service
        # Shared across request-scoped instances (the container owns the dicts).
        self._snapshot_reader = snapshot_reader
        self._tasks: dict = tasks if tasks is not None else {}
        self._answer_access: dict = access if access is not None else {}
        #: Configured keyword profile, used for the server-computed receipt.
        self._keyword_profile = keyword_profile
        #: Deployment-level retrieval arm; credentials-free and never client-set.
        self._retrieval_mode = retrieval_mode
        self._retrieval_fetch_k = retrieval_fetch_k
        self._candidate_pool_k = candidate_pool_k
        self._trace = trace

    async def _record_trace(self, answer_id: str, stage: str, **kwargs) -> None:
        if self._trace is not None:
            try:
                await self._trace.record(answer_id=answer_id, stage=stage, **kwargs)
            except Exception:
                pass

    async def create(self, request: CreateSession, principal: Principal) -> Session:
        if not isinstance(principal, Principal):
            raise PermissionDenied("create session")
        session = Session(
            session_id=f"session_{uuid.uuid4().hex}",
            principal_id=principal.principal_id,
            selection=request.selection or AutoSelectionFallback(),
            scope_revision=1,
            history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
            inference=request.inference or InferenceSelection(),
            inference_revision=1,
        )
        return await self._repository.create_session(session)

    async def get(self, session_id: str, principal: Principal) -> Session:
        session = await self._repository.get_session(session_id)
        self._authorize(session, principal)
        return session

    @staticmethod
    def _authorize(session: object, principal: Principal) -> None:
        if session.principal_id != principal.principal_id:
            raise PermissionDenied("access session")

    async def history(
        self, session_id: str, principal: Principal, access: AccessScope | None = None
    ) -> list:
        await self.get(session_id, principal)
        turns = await self._repository.list_turns(session_id)
        if not isinstance(access, AccessScope):
            return turns
        # Plan §3.2.6: revoking a KB must also close its historical turns. Each
        # stored turn is re-authorized against the *current* server grant, not
        # the one it was accepted under; a turn whose pinned KBs are no longer
        # granted is omitted instead of served with its answer text.
        granted = set(access.kb_ids)
        visible: list = []
        for turn in turns:
            scope = getattr(turn, "resolved_scope", None)
            if scope is not None:
                if {target.kb_id for target in scope.targets} <= granted:
                    visible.append(turn)
                continue
            # A turn with no pinned scope (refused/failed) carries no corpus
            # scope of its own; re-check the stored answer for citations it may
            # still hold.
            answer = await self._repository.get_answer(turn.answer_id)
            if self._answer_authorized(answer, access):
                visible.append(turn)
        return visible

    @staticmethod
    def _answer_kb_ids(answer: Answer) -> set[str]:
        """Knowledge bases whose *content* an answer actually carries.

        ``requested_selection`` is deliberately excluded: it names what the
        caller asked for, and a rejected request may name a base the caller
        never had. Authorization must follow the content that was read and
        cited, not the request that was refused.
        """
        kb_ids: set[str] = set(answer.used_kb_ids)
        scope = answer.resolved_scope
        if scope is not None:
            kb_ids.update(target.kb_id for target in scope.targets)
        kb_ids.update(citation.kb_id for citation in answer.citations)
        kb_ids.update(source.citation.kb_id for source in answer.source_evidence)
        return kb_ids

    def _answer_authorized(self, answer: Answer, access: AccessScope) -> bool:
        """True when every KB the answer references is still in the grant."""
        return self._answer_kb_ids(answer) <= set(access.kb_ids)

    def _require_answer_access(self, answer: Answer, access: AccessScope) -> None:
        if not self._answer_authorized(answer, access):
            # Deliberately the same refusal as a foreign session: an answer
            # outside the current grant must not disclose its text, citations
            # or events, even to the principal who originally asked.
            raise PermissionDenied("read answer")

    async def get_selection(self, session_id: str, principal: Principal) -> SessionSelection:
        session = await self.get(session_id, principal)
        return SessionSelection(
            session_id=session.session_id,
            selection=session.selection,
            scope_revision=session.scope_revision,
            history_policy=session.history_policy,
        )

    async def update_selection(
        self, session_id: str, request: UpdateSessionSelection, principal: Principal
    ) -> SessionSelection:
        await self.get(session_id, principal)
        updated = await self._repository.update_selection(
            session_id,
            request.selection,
            request.history_policy,
            request.expected_scope_revision,
        )
        return SessionSelection(
            session_id=updated.session_id,
            selection=updated.selection,
            scope_revision=updated.scope_revision,
            history_policy=updated.history_policy,
        )

    async def get_inference(self, session_id: str, principal: Principal) -> SessionInference:
        session = await self.get(session_id, principal)
        return SessionInference(
            session_id=session.session_id,
            inference=session.inference,
            inference_revision=session.inference_revision,
        )

    async def update_inference(
        self, session_id: str, request: UpdateSessionInference, principal: Principal
    ) -> SessionInference:
        await self.get(session_id, principal)
        updated = await self._repository.update_inference(
            session_id, request.inference, request.expected_inference_revision
        )
        return SessionInference(
            session_id=updated.session_id,
            inference=updated.inference,
            inference_revision=updated.inference_revision,
        )

    async def get_answer(
        self, answer_id: str, principal: Principal, access: AccessScope | None = None
    ) -> Answer:
        answer = await self._repository.get_answer(answer_id)
        session = await self._repository.get_session(answer.session_id)
        self._authorize(session, principal)
        if isinstance(access, AccessScope):
            self._require_answer_access(answer, access)
        return answer

    async def idempotent_answer(
        self,
        key: str,
        request: SubmitAnswer,
        principal: Principal,
        session_id: str | None = None,
        access: AccessScope | None = None,
    ) -> Answer | None:
        """The answer a previous request already recorded for this key.

        Plan §5.2 requires this lookup *before* creating a session. ``/v1/ask``
        without a session id auto-creates one; a retry of the same key must
        replay the first answer (and its session) rather than attach the key to
        a brand-new session and then be rejected as a cross-session reuse.

        The record is only replayed when it belongs to the same request: the
        stored hash must match, and a caller that names a session must get an
        answer recorded in that session. Otherwise this is a key reused for a
        different request, never a silent cross-session replay (§5.2).
        """
        if not key:
            return None
        existing = await self._repository.find_idempotent(principal.principal_id, "answer", key)
        if existing is None:
            return None
        session = await self._repository.get_session(existing.session_id)
        self._authorize(session, principal)
        if isinstance(access, AccessScope):
            self._require_answer_access(existing, access)
        if session_id is not None and existing.session_id != session_id:
            raise Conflict(
                f"idempotency key {key} for session {session_id}",
                f"it was first used for session {existing.session_id}",
            )
        stored_hash = await self._repository.request_hash_for(existing.answer_id)
        if stored_hash and stored_hash != _request_hash(request):
            raise Conflict(
                f"idempotency key {key} for a different request",
                "a different question/selection was recorded for this key",
            )
        return existing

    async def cancel(
        self, answer_id: str, principal: Principal, access: AccessScope | None = None
    ) -> Answer:
        answer = await self.get_answer(answer_id, principal, access)
        if answer.status != AnswerTerminal.PENDING:
            return answer
        task = self._tasks.get(answer_id)
        if task is not None and not task.done():
            # Let the executor own the terminal write: it has the pinned binding
            # and scope needed for a valid terminal event, and it stops the
            # provider stream at the same safe point.
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            current = await self._repository.get_answer(answer_id)
            if current.status != AnswerTerminal.PENDING:
                return current
            # The task was cancelled before it entered execute() (scheduled but
            # never started), so it wrote nothing: persist the terminal state
            # here rather than returning a row that stays pending forever.
            return await self._cancel_without_executor(answer)
        # No live executor (the process restarted, or the task never started):
        # persist the durable terminal state and its event here.
        return await self._cancel_without_executor(answer)

    async def _cancel_without_executor(self, answer: Answer) -> Answer:
        answer_id = answer.answer_id
        events = await self._repository.read_events(answer_id, 0, 10000)
        if events:
            from qa_contracts.answers import AnswerCancelledData, AnswerCancelledV2

            # A lost executor may have persisted verified deltas. Preserve that
            # exact prefix and commit its cancelled snapshot and event atomically.
            if events[-1].event in {
                "answer.completed",
                "answer.refused",
                "answer.failed",
                "answer.cancelled",
            }:
                return await self._repository.get_answer(answer_id)
            execution = await self._repository.answer_execution(answer_id)
            cancelled = self._with_verified_prefix(answer, events).model_copy(
                update={
                    "status": AnswerTerminal.CANCELLED,
                    "refusal_reason": "cancelled",
                    "coverage_note": "执行已取消，保留此前通过校验的内容。",
                }
            )
            event = AnswerCancelledV2(
                answer_id=answer_id,
                session_id=answer.session_id,
                seq=events[-1].seq + 1,
                scope_revision=execution["scope_revision"],
                inference_revision=execution["inference_revision"],
                binding_id=events[-1].binding_id,
                scope_id=events[-1].scope_id,
                data=AnswerCancelledData(
                    reason="cancelled", incomplete=cancelled.incomplete, answer=cancelled
                ),
            )
            return await self._repository.finalize_answer_with_event(
                answer_id, cancelled, AnswerTerminal.PENDING.value, event
            )
        cancelled = await self._repository.cancel_answer(answer_id, AnswerTerminal.PENDING.value)
        if not events or events[-1].event not in {
            "answer.completed",
            "answer.refused",
            "answer.failed",
            "answer.cancelled",
        }:
            from qa_contracts.answers import AnswerCancelledData, AnswerCancelledV2

            execution = await self._repository.answer_execution(answer_id)
            event = AnswerCancelledV2(
                answer_id=answer_id,
                session_id=answer.session_id,
                seq=(events[-1].seq if events else 0) + 1,
                scope_revision=execution["scope_revision"],
                inference_revision=execution["inference_revision"],
                binding_id=getattr(events[-1], "binding_id", None) if events else None,
                scope_id=getattr(events[-1], "scope_id", None) if events else None,
                data=AnswerCancelledData(reason="cancelled", incomplete=False),
            )
            await self._repository.append_event(answer_id, event)
        return cancelled

    async def answer_events(
        self,
        answer_id: str,
        principal: Principal,
        after: int = 0,
        limit: int = 200,
        access: AccessScope | None = None,
    ) -> list:
        await self.get_answer(answer_id, principal, access)
        return await self._repository.read_events(answer_id, after, limit)

    async def get_citation(
        self, answer_id: str, citation_id: str, principal: Principal, access: AccessScope
    ):
        detail, _citation, _answer = await self._resolve_citation(
            answer_id, citation_id, principal, access
        )
        try:
            from .citation_reading import CitationReadingService

            if self._evidence_reader is not None and _answer.resolved_scope is not None:
                reader = CitationReadingService(self._evidence_reader)
                reading = await reader.for_citation(
                    _citation, _answer.resolved_scope, access
                )
                detail.context = reading.context()
                detail.document_id = reading.revision.document_id
                detail.document_path, detail.document_markdown_path = reader.document_paths(
                    answer_id, citation_id
                )
        except FeatureNotImplemented:
            # A deployment without the reading projection still serves the
            # original citation detail; the additive fields stay empty.
            pass
        return detail

    async def _resolve_citation(
        self, answer_id: str, citation_id: str, principal: Principal, access: AccessScope
    ):
        answer = await self.get_answer(answer_id, principal, access)
        citation = next(
            (
                item
                for item in [
                    *answer.citations,
                    *(source.citation for source in answer.source_evidence),
                ]
                if item.citation_id == citation_id
            ),
            None,
        )
        resolver = self._citation_resolver
        if citation is None or resolver is None or answer.resolved_scope is None:
            raise NotFound("citation")
        detail = await resolver.resolve(citation, answer.resolved_scope, access)
        return detail, citation, answer

    async def citation_reading(
        self,
        answer_id: str,
        citation_id: str,
        principal: Principal,
        access: AccessScope,
    ):
        """Authorized reading projection for one citation of one answer.

        The citation is resolved through the same path as the existing citation
        detail (answer owner, current KB grant, frozen chunk and revision
        identity). Only then is its revision read from the pinned snapshot; the
        current document body is never consulted.
        """
        from .citation_reading import CitationReadingService

        detail, citation, answer = await self._resolve_citation(
            answer_id, citation_id, principal, access
        )
        if answer.resolved_scope is None:
            raise NotFound("citation")
        reader = CitationReadingService(self._evidence_reader)
        reading = await reader.for_citation(citation, answer.resolved_scope, access)
        detail.context = reading.context()
        detail.document_id = reading.revision.document_id
        detail.document_path, detail.document_markdown_path = reader.document_paths(
            answer_id, citation_id
        )
        return reading, detail

    async def catalog(self, query, principal: Principal, access: AccessScope):
        from qa_infrastructure.catalog import AuthorizedKnowledgeCatalog

        if not isinstance(access, AccessScope):
            raise PermissionDenied("list catalog")
        catalog = AuthorizedKnowledgeCatalog(
            source=self._knowledge_repository.all
            if self._knowledge_repository is not None
            else None
        )
        return await catalog.list_authorized(access, query)

    async def preview_selection(self, request, principal: Principal, access: AccessScope):
        if self._qa is None:
            raise NotFound("qa service")
        if not isinstance(access, AccessScope):
            raise PermissionDenied("preview selection")
        inference = request.inference or InferenceSelection()
        self._require_inference_access(inference, access)
        context = RoutingContext()
        prepared = await self._qa.prepare_selection(
            request.question, request.selection, context, access
        )
        # §3.6: a preview that really probes the candidates must pin the same
        # roles a search would. The vector path needs a candidate embedder for
        # every vector-backed scope; an empty binding made preview fail with
        # MODEL_CAPABILITY_MISSING even when a suitable embedder was configured.
        binding = await self._search_binding(
            SearchRequest(
                question=request.question,
                selection=request.selection,
                inference=request.inference,
            ),
            inference,
            access,
        )
        return await self._qa.select(request.question, prepared, context, binding)

    async def _begin_model_call(self, answer_id: str) -> str | None:
        calls = getattr(self._model_service, "_calls", None)
        if calls is None:
            return None
        from qa_contracts.models import BindingOwner, ModelCall, ModelRole

        call = ModelCall(
            call_id=f"call_{uuid.uuid4().hex}",
            owner=BindingOwner(owner_kind="answer", owner_id=answer_id),
            role=ModelRole.GENERATOR,
            step=0,
        )
        await calls.begin(call)
        return call.call_id

    async def _finish_model_call(
        self,
        call_id: str | None,
        *,
        failed: bool,
        cancelled: bool = False,
        output_tokens: int = 0,
    ) -> None:
        if call_id is None:
            return
        from qa_contracts.models import CallResult

        if cancelled:
            # The provider may have produced part of the output; the true usage
            # is unknown and must not be replayed or billed as a known call.
            await self._model_service._calls.mark_unknown(
                call_id, "answer cancelled while the model call was in flight"
            )
            return
        await self._model_service._calls.finish(
            call_id,
            CallResult(
                call_id=call_id,
                outcome="failed" if failed else "ok",
                output_tokens=output_tokens,
            ),
            "started",
        )

    async def submit(
        self,
        session_id: str,
        request: SubmitAnswer,
        principal: Principal,
        access: AccessScope,
        *,
        key: str | None = None,
    ) -> Answer:
        """Accept and run one answer synchronously (single-request clients)."""
        accepted = await self.accept(session_id, request, principal, access, key=key)
        if accepted.status != AnswerTerminal.PENDING:
            return accepted
        return await self.execute(accepted.answer_id, principal)

    async def accept_compat(
        self, request: SubmitAnswer, principal: Principal, access: AccessScope,
        *, client_questions: tuple[str, ...],
    ) -> Answer:
        session = await self.create(
            CreateSession(selection=request.selection, inference=request.inference), principal
        )
        answer = await self.accept(session.session_id, request, principal, access)
        self.start(answer.answer_id, access, client_questions=client_questions)
        return answer

    async def accept_ask(
        self,
        request: SubmitAnswer,
        principal: Principal,
        access: AccessScope,
        *,
        session_id: str | None = None,
        key: str | None = None,
    ) -> Answer:
        """Atomically replay or auto-create a session and accept an ask request.

        Serializing the idempotency lookup, optional auto-session creation, and
        answer acceptance inside a single ``BEGIN IMMEDIATE`` transaction ensures
        concurrent ``POST /v1/ask`` calls with ``session_id=None`` and the same
        ``Idempotency-Key`` converge on a single session, answer, and execution.
        """
        store = getattr(self._repository, "_store", None)
        if store is not None and hasattr(store, "transaction"):
            async with store.transaction():
                return await self._accept_ask_in_tx(
                    request, principal, access, session_id=session_id, key=key
                )
        return await self._accept_ask_in_tx(
            request, principal, access, session_id=session_id, key=key
        )

    async def _accept_ask_in_tx(
        self,
        request: SubmitAnswer,
        principal: Principal,
        access: AccessScope,
        *,
        session_id: str | None,
        key: str | None,
    ) -> Answer:
        if key:
            existing = await self.idempotent_answer(
                key, request, principal, session_id, access=access
            )
            if existing is not None:
                return await self.get_answer(existing.answer_id, principal, access)
        target_session_id = session_id
        if target_session_id is None:
            created = await self.create(
                CreateSession(selection=request.selection, inference=request.inference),
                principal,
            )
            target_session_id = created.session_id
        return await self.accept(
            target_session_id,
            request,
            principal,
            access,
            key=key,
        )

    async def accept(
        self,
        session_id: str,
        request: SubmitAnswer,
        principal: Principal,
        access: AccessScope,
        *,
        key: str | None = None,
    ) -> Answer:
        """Persist an accepted answer and its immutable binding, without generating.

        This is the asynchronous contract used by ``POST .../answers``: the
        response is a durable ``pending`` answer whose generation events can be
        followed live from ``GET /v1/answers/{id}/events``.
        """
        if self._qa is None:
            raise NotFound("qa service")
        if not isinstance(access, AccessScope):
            raise PermissionDenied("submit answer")
        request_hash = _request_hash(request)
        if key:
            existing = await self._repository.find_idempotent(principal.principal_id, "answer", key)
            if existing is not None:
                session = await self._repository.get_session(existing.session_id)
                self._authorize(session, principal)
                self._require_answer_access(existing, access)
                # A key is scoped to the session it was first used in. The
                # lookup above matches on principal + key only, so without this
                # check a key reused in another session returned that other
                # session's answer (and its text) to this request (§5.2).
                if existing.session_id != session_id:
                    raise Conflict(
                        f"idempotency key {key} for session {session_id}",
                        f"it was first used for session {existing.session_id}",
                    )
                # The same key with a different body is a conflict, never a
                # silent replay of the first answer.
                stored_hash = await self._repository.request_hash_for(existing.answer_id)
                if stored_hash and stored_hash != request_hash:
                    raise Conflict(
                        f"idempotency key {key} for a different request",
                        "a different question/selection was recorded for this key",
                    )
                return existing
        session = await self.get(session_id, principal)
        selection = request.selection or session.selection
        inference = request.inference or session.inference
        # Validate inference policy/profile access before checking runtime/profile
        # availability so disallowed policies consistently fail with 403 even when
        # no model runtime is configured.
        self._require_inference_access(inference, access)
        if self._model_service is None:
            # Distinguish the two operator states instead of one opaque 503:
            # (a) no runtime is configured at all, or (b) a runtime exists but
            # no inference profile was discovered/bound yet.
            if inference.profile_id is None:
                raise ProviderUnavailable(
                    "no model runtime is configured: start the service through"
                    " `python scripts/run.py up` (it loads .env and probes"
                    " http://127.0.0.1:11434), or export QA_RUNTIME_TARGETS and"
                    " QA_RUNTIME_ENDPOINTS before starting qa-api"
                )
            raise ProviderUnavailable(
                "no model runtime is configured: the selected inference profile"
                " cannot be used without a configured runtime; start through"
                " `python scripts/run.py up` or set QA_RUNTIME_TARGETS and"
                " QA_RUNTIME_ENDPOINTS"
            )
        if inference.profile_id is None:
            raise ProviderUnavailable(
                "no inference profile is configured: run model discovery"
                " (POST /v1/models/discovery, or the admin model page) and create"
                " an inference profile before asking questions"
            )
        binding = await self._model_service.build_binding(
            inference.profile_id, await self._active_scopes(access, selection)
        )
        binding = self._preflight_binding(inference, binding, access)
        effective_inference = EffectiveInference(
            selection=inference,
            profile_revision=getattr(binding, "profile_revision", None),
            source="request",
        )
        # Plan §3.5/§5.2: acceptance captures the next turn's defaults in one
        # transaction. The binding above is built outside it, so a PATCH that
        # committed in between moved the session revisions; ``accept_answer``
        # detects that and this loop re-resolves against the newer defaults
        # instead of recording an old selection/revision for a new answer.
        from qa_contracts.errors import Conflict as RevisionConflict

        answer = None
        for _attempt in range(3):
            try:
                answer = await self._repository.accept_answer(
                    session_id,
                    request,
                    selection,
                    session.scope_revision,
                    effective_inference,
                    session.inference_revision,
                    key or "",
                    request_hash,
                    binding=binding,
                    access=access,
                )
                break
            except RevisionConflict as error:
                if not str(error.expected).startswith("session revision"):
                    raise
                # A concurrent PATCH won; resolve the next attempt from the new
                # defaults, which are now the ones this answer must record.
                session = await self.get(session_id, principal)
                selection = request.selection or session.selection
                inference = request.inference or session.inference
                self._require_inference_access(inference, access)
                if inference.profile_id is None:
                    raise ProviderUnavailable(
                        "an inference profile is required for answer generation"
                    ) from None
                binding = await self._model_service.build_binding(
                    inference.profile_id, await self._active_scopes(access, selection)
                )
                binding = self._preflight_binding(inference, binding, access)
                effective_inference = EffectiveInference(
                    selection=inference,
                    profile_revision=getattr(binding, "profile_revision", None),
                    source="request",
                )
        else:
            raise RevisionConflict(
                "a stable session revision", "concurrent session updates kept winning"
            )
        assert answer is not None
        self._require_answer_access(answer, access)
        from qa_contracts.models import BindingOwner

        repository = getattr(self._model_service, "_repository", None)
        if repository is not None:
            await repository.save_binding(
                BindingOwner(owner_kind="answer", owner_id=answer.answer_id),
                binding,
            )
        self._answer_access[answer.answer_id] = access
        return answer

    async def _active_scopes(self, access: AccessScope, selection: object | None = None) -> list:
        """Search scopes this request may resolve to, for embedder binding.

        An explicit selection may pin an older published version, so those
        versions are included too; otherwise only the active version is used.
        Only "no such KB / no active version" is skipped; any other failure
        surfaces instead of silently producing a binding that looks unconfigured.
        """
        if self._snapshot_reader is None or not isinstance(access, AccessScope):
            return []
        from qa_contracts.errors import NotFound
        from qa_contracts.selection import ExplicitSelection, PinnedKBTarget

        requested: dict[str, set[str | None]] = {}
        if isinstance(selection, ExplicitSelection):
            for target in selection.targets:
                requested.setdefault(target.kb_id, set()).add(target.version_id)
        scopes = []
        for kb_id in access.kb_ids:
            try:
                kb = await self._knowledge_repository.get(kb_id)
            except NotFound:
                continue
            versions = requested.get(kb_id, {None})
            for version in versions:
                version_id = version or kb.active_version_id
                if version_id is None:
                    continue
                scopes.append(
                    await self._snapshot_reader.search_scope(
                        PinnedKBTarget(kb_id=kb_id, version_id=version_id), access
                    )
                )
        return scopes

    async def _search_binding(
        self, request: SearchRequest, inference: InferenceSelection, access: AccessScope
    ) -> InferenceBinding:
        self._require_inference_access(inference, access)
        profile_id = inference.profile_id
        if profile_id is None and self._model_service is not None:
            # Profiles live in the model repository, not the conversation one.
            repository = getattr(self._model_service, "_repository", None)
            if repository is not None:
                profiles = await repository.list_profiles(access)
                profile_id = next(
                    (profile.profile_id for profile in profiles.items
                     if profile.policy_default == inference.policy),
                    None,
                )
        if profile_id is not None and self._model_service is not None:
            binding = await self._model_service.build_binding(
                profile_id, await self._active_scopes(access, request.selection)
            )
            return self._apply_inference_policy(inference, binding, access)
        # Keyword-only snapshots need no roles; a vector-backed scope will fail
        # closed with MODEL_CAPABILITY_MISSING if no profile was configured.
        return InferenceBinding(binding_id=f"binding_{uuid.uuid4().hex}", policy=inference.policy)

    @staticmethod
    def _require_inference_access(
        inference: InferenceSelection, access: AccessScope
    ) -> None:
        if not isinstance(access, AccessScope):
            raise PermissionDenied("use inference configuration")
        allowed_policies = set(getattr(access, "allowed_policies", []) or [])
        if inference.policy not in allowed_policies:
            granted = ", ".join(sorted(p.value for p in allowed_policies)) or "none"
            raise PermissionDenied(
                f"inference policy {inference.policy.value} is not allowed"
                f" (server grants: {granted})"
            )
        if inference.profile_id is not None:
            allowed_profiles = set(getattr(access, "allowed_profile_ids", []) or [])
            if inference.profile_id not in allowed_profiles:
                raise PermissionDenied(
                    f"inference profile {inference.profile_id} is outside the"
                    " server-authorized profile set"
                )

    @staticmethod
    def _apply_inference_policy(
        inference: InferenceSelection, binding: InferenceBinding, access: AccessScope,
    ) -> InferenceBinding:
        from qa_contracts.models import ExecutionLocation, InferencePolicy

        ConversationService._require_inference_access(inference, access)
        if binding.policy == inference.policy:
            return binding
        if inference.policy == InferencePolicy.LOCAL_ONLY and any(
            bound.location != ExecutionLocation.LOCAL
            for bound in [*binding.roles, *(item.binding for item in binding.candidate_embedders)]
        ):
            raise PermissionDenied("a local_only request cannot bind a remote model")
        return binding.model_copy(update={
            "policy": inference.policy,
            "roles": [
                bound.model_copy(update={"policy": inference.policy}) for bound in binding.roles
            ],
            "candidate_embedders": [
                item.model_copy(update={
                    "binding": item.binding.model_copy(update={"policy": inference.policy}),
                })
                for item in binding.candidate_embedders
            ],
        })

    @staticmethod
    def _preflight_binding(
        inference: InferenceSelection, binding: InferenceBinding, access: AccessScope,
    ) -> InferenceBinding:
        from qa_contracts.models import ModelRole

        binding = ConversationService._apply_inference_policy(inference, binding, access)
        if not any(bound.role == ModelRole.GENERATOR for bound in binding.roles):
            raise ModelCapabilityMissing(ModelRole.GENERATOR.value)
        return binding

    def start(
        self, answer_id: str, access: AccessScope, *, client_questions: tuple[str, ...] = ()
    ) -> None:
        """Run a pending answer in the background; safe to call once per answer."""
        if answer_id in self._tasks and not self._tasks[answer_id].done():
            return
        task = asyncio.create_task(self._run(answer_id, access, client_questions))
        self._tasks[answer_id] = task

        def _forget(_task: asyncio.Task) -> None:
            self._tasks.pop(answer_id, None)

        task.add_done_callback(_forget)

    async def _run(
        self, answer_id: str, access: AccessScope, client_questions: tuple[str, ...] = ()
    ) -> None:
        try:
            await self.execute(answer_id, access=access, client_questions=client_questions)
        except asyncio.CancelledError:
            raise
        except Exception:
            # ``execute`` already persisted a terminal state for every failure
            # it caught. Anything escaping here is a persistence failure; leave
            # the row as it is rather than inventing a second terminal event.
            return

    async def execute(
        self,
        answer_id: str,
        principal: Principal | None = None,
        *,
        access: AccessScope | None = None,
        client_questions: tuple[str, ...] = (),
    ) -> Answer:
        """Run one pending answer to a terminal state, persisting every event.

        The answer keeps the selection/inference revisions and binding recorded
        at acceptance; nothing in this method re-reads the mutable session.

        Every failure before the generator loop must still produce a durable
        terminal row + event: there is no pending retry worker, so "leave it
        pending for a retry" is an unrecoverable hang for the client.
        """
        if self._qa is None:
            raise NotFound("qa service")
        if principal is not None:
            answer = await self.get_answer(answer_id, principal)
        else:
            answer = await self._repository.get_answer(answer_id)
        if answer.status != AnswerTerminal.PENDING:
            return answer
        try:
            if client_questions:
                return await self._execute_pending(answer, access=access, clients=client_questions)
            return await self._execute_pending(answer, access=access)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            return await self._fail_before_loop(answer, error)

    async def _execute_pending(
        self, answer: Answer, *, access: AccessScope | None, clients: tuple[str, ...] = ()
    ) -> Answer:
        answer_id = answer.answer_id
        await self._record_trace(
            answer_id,
            "request.accepted",
            message="开始执行已接收问题。",
            payload={"question": answer.question},
        )
        execution = await self._repository.answer_execution(answer_id)
        binding = await self._binding_for(execution)
        frozen_access = access or execution["access"] or self._answer_access.get(answer_id)
        if not isinstance(frozen_access, AccessScope):
            raise ProviderUnavailable("answer has no server-derived access scope")
        if answer.effective_inference is None:
            raise ProviderUnavailable("answer has no pinned inference selection")
        pinned = PinnedRequestContext(
            session_id=answer.session_id,
            answer_id=answer.answer_id,
            principal_id=frozen_access.principal_id,
            scope_revision=execution["scope_revision"],
            inference_revision=execution["inference_revision"],
            effective_selection=EffectiveSelection(
                selection=answer.requested_selection or AutoSelectionFallback(),
                source="session",
            ),
            effective_inference=answer.effective_inference,
            access=frozen_access,
        )
        previous = await self._repository.prior_answer_context(answer.session_id, answer_id)
        history_policy = await self._history_policy(answer.session_id, pinned.scope_revision)
        has_rewriter = any(role.role == ModelRole.REWRITER for role in binding.roles)
        has_reference = bool(_EXPLICIT_REFERENCE.search(answer.question))
        selection_question: str | None = answer.question
        anchor = None
        rewrite_reason = "disabled"
        if has_rewriter:
            history, anchor = await self._followup_history(
                answer.question, previous, pinned, history_policy
            )
            if clients:
                history = [{"question": text} for text in clients] + history
            rewrite_reason = "no_history"
            if history:
                stub = GenerationRequest(
                    generation_id=f"generation_{uuid.uuid4().hex}",
                    answer_id=answer_id,
                    session_id=answer.session_id,
                    scope_revision=pinned.scope_revision,
                    inference_revision=pinned.inference_revision,
                    binding_id=binding.binding_id,
                    question=answer.question,
                    prompt="pending",
                )
                try:
                    selection_question = await self._qa.rewrite_question(
                        answer.question, history, binding, stub
                    )
                    rewrite_reason = (
                        "clarification" if selection_question is None
                        else "resolved" if selection_question != answer.question
                        else "standalone"
                    )
                except (
                    TimeoutError, ValueError, ProviderUnavailable, FeatureNotImplemented,
                    ModelUnavailable, ModelChanged,
                ) as error:
                    rewrite_reason = type(error).__name__
                    if has_reference:
                        selection_question = None
            elif has_reference:
                selection_question = None

        async def select(question: str):
            selection = pinned.effective_selection.selection
            routing = RoutingContext()
            prepared = await self._qa.prepare_selection(question, selection, routing, frozen_access)
            retries = 0
            while True:
                try:
                    return await self._qa.select_and_retrieve(
                        question, prepared, routing, binding, frozen_access,
                        top_k=self._candidate_pool_k,
                    )
                except TransientProviderError as error:
                    delay = provider_retry_delay(error, retries)
                    if delay is None:
                        raise
                    retries += 1
                    await self._record_trace(
                        answer_id, "provider.retry",
                        details={
                            "stage": "retrieval", "retry": retries, "delay_ms": int(delay * 1000),
                        },
                    )
                    await asyncio.sleep(delay)

        if selection_question is not None:
            result, selected = await select(selection_question)
            if (
                selection_question != answer.question
                and anchor is not None
                and selected is not None
                and _segment_id(selected.scope) != anchor
            ):
                # A concurrent publish or a different auto-routed base can change
                # the scope between history validation and the retrieval capture.
                rewrite_reason = "scope_changed"
                selection_question = None if has_reference else answer.question
                if selection_question is not None:
                    result, selected = await select(selection_question)
        if selection_question is None:
            selected = None
            result = SelectionResult(
                status=SelectionStatus.NEEDS_CLARIFICATION,
                mode=pinned.effective_selection.selection.mode,
                reason="the object of the follow-up could not be determined",
            )
        retrieval_question = (
            selection_question if selection_question != answer.question else None
        )
        await self._record_trace(
            answer_id,
            "query.rewrite",
            details={"changed": retrieval_question is not None, "reason_code": rewrite_reason},
            payload={
                "original_question": answer.question,
                "retrieval_question": selection_question,
            },
        )
        if result.status != SelectionStatus.RESOLVED or selected is None:
            # The stream must still end with a terminal event, or every SSE
            # client waits forever for an answer the row already marked refused.
            final = answer.model_copy(
                update={
                    "status": AnswerTerminal.REFUSED,
                    "refusal_reason": result.status.value,
                    "selection_result": result,
                }
            )
            return await self._finish_with_terminal_event(
                final,
                reason=result.status.value,
                binding_id=binding.binding_id,
                scope_revision=pinned.scope_revision,
                inference_revision=pinned.inference_revision,
                scope_id=None,
            )
        segment_id = _segment_id(selected.scope)
        turns = [
            turn for earlier, turn, _, _ in previous
            if self._answer_authorized(earlier, frozen_access)
        ]
        inference = pinned.effective_inference
        # Each ResolvedScope carries a fresh resolved_at, so compare the pinned
        # targets (and policy) rather than whole-model equality; otherwise even
        # a turn from the same segment is rejected by PinnedAnswerContext.
        pinned_turns = [
            turn
            for turn in turns
            if isinstance(turn, PinnedTurn)
            and turn.segment_id == segment_id
            and turn.scope_revision == pinned.scope_revision
            and turn.inference_revision == pinned.inference_revision
            and turn.effective_inference.selection == inference.selection
            and turn.effective_inference.profile_revision == inference.profile_revision
        ]
        # PinnedAnswerCall requires the call scope and every history turn to be
        # the same object value, and each ResolvedScope has its own resolved_at.
        call_scope = pinned_turns[0].resolved_scope if pinned_turns else selected.scope
        pinned_turns = [
            turn.model_copy(update={"resolved_scope": call_scope}) for turn in pinned_turns
        ]
        selected = SelectedRetrieval(
            # Preserve the identity of the request at the public boundary.
            question=answer.question,
            scope=call_scope,
            binding_id=selected.binding_id,
            hits=selected.hits,
        )
        context = PinnedAnswerContext(
            session_id=answer.session_id,
            answer_id=answer.answer_id,
            scope_revision=pinned.scope_revision,
            inference_revision=pinned.inference_revision,
            principal_id=frozen_access.principal_id,
            resolved_scope=call_scope,
            effective_inference=answer.effective_inference,
            access=frozen_access,
            current_segment_id=segment_id,
            turns=pinned_turns,
            carry_user_questions=[
                *clients,
                *_carry_user_questions(
                    turns, pinned_turns, segment_id, frozen_access,
                    session_history_policy=history_policy,
                ),
            ],
        )
        generation = GenerationRequest(
            generation_id=f"generation_{uuid.uuid4().hex}",
            answer_id=answer.answer_id,
            session_id=answer.session_id,
            scope_revision=pinned.scope_revision,
            inference_revision=pinned.inference_revision,
            binding_id=binding.binding_id,
            question=answer.question,
            prompt="pending",
        )
        events = []
        call_id = (
            None
            if getattr(self._qa, "organized_answers", False)
            else await self._begin_model_call(answer.answer_id)
        )
        call_finished = False
        # Record the resolved scope before execution so a failure path can emit a
        # terminal event with the same revisions as the successful path.
        scoped = answer.model_copy(
            update={
                "resolved_scope": selected.scope,
                "binding": binding,
                "retrieval_receipt": await self._answer_receipt(
                    selected, binding, top_k=self._candidate_pool_k, access=frozen_access
                ),
            }
        )
        cancelled = False
        terminal_final: Answer | None = None
        segment_recorded = False
        try:
            async for event in self._qa.answer_selected(
                generation,
                context,
                pinned,
                binding,
                selected,
                retrieval_question=retrieval_question,
            ):
                events.append(event)
                if event.event in {
                    "answer.completed",
                    "answer.refused",
                    "answer.failed",
                    "answer.cancelled",
                }:
                    # Finish the model-call audit first, then commit the terminal
                    # row, its history segment (completed answers only) and the
                    # terminal event as one transaction. A client that sees the
                    # event must never read a ``pending`` row or an ``ok`` call
                    # whose answer is not yet terminal.
                    failed = event.event != "answer.completed"
                    await self._finish_model_call(
                        call_id,
                        failed=failed,
                        cancelled=event.event == "answer.cancelled",
                        output_tokens=sum(
                            len(getattr(item.data, "text", ""))
                            for item in events
                            if item.event == "answer.delta"
                        ),
                    )
                    call_finished = True
                    # Map from the scoped copy: a refusal has no answer payload,
                    # and using the pre-retrieval copy would erase the resolved
                    # scope and binding this run just pinned. A completed
                    # generator payload may omit them too, so always merge the
                    # scoped values back into the durable row.
                    terminal_final = self._terminal_answer(scoped, event).model_copy(
                        update={
                            "resolved_scope": scoped.resolved_scope,
                            "binding": binding,
                            "retrieval_receipt": scoped.retrieval_receipt,
                        }
                    )
                    segment = (
                        segment_id
                        if terminal_final.status == AnswerTerminal.COMPLETED
                        and terminal_final.answer_mode not in {"source_only", "partial"}
                        else None
                    )
                    terminal_final = await self._repository.finalize_answer_with_event(
                        answer.answer_id,
                        terminal_final,
                        AnswerTerminal.PENDING.value,
                        event,
                        segment_id=segment,
                        unanswered_issue=self._unanswered_issue(terminal_final),
                    )
                    segment_recorded = segment is not None
                    continue
                await self._repository.append_event(answer.answer_id, event)
        except asyncio.CancelledError:
            cancelled = True
            # The generator persisted its own answer.cancelled event before
            # re-raising; make the durable row agree with that event.
            if terminal_final is None:

                async def finalize_cancelled():
                    from qa_contracts.answers import AnswerCancelledData, AnswerCancelledV2

                    persisted = await self._repository.read_events(answer.answer_id, 0, 10000)
                    current = await self._repository.get_answer(answer.answer_id)
                    if current.status != AnswerTerminal.PENDING:
                        return current
                    prefix = self._with_verified_prefix(scoped, persisted).model_copy(
                        update={
                            "status": AnswerTerminal.CANCELLED,
                            "refusal_reason": "cancelled",
                            "coverage_note": "执行已取消，保留此前通过校验的内容。",
                        }
                    )
                    terminal = AnswerCancelledV2(
                        answer_id=answer.answer_id,
                        session_id=answer.session_id,
                        seq=(persisted[-1].seq if persisted else 0) + 1,
                        scope_revision=pinned.scope_revision,
                        inference_revision=pinned.inference_revision,
                        binding_id=persisted[-1].binding_id if persisted else None,
                        scope_id=persisted[-1].scope_id if persisted else None,
                        data=AnswerCancelledData(
                            reason="cancelled", incomplete=prefix.incomplete, answer=prefix
                        ),
                    )
                    return await self._repository.finalize_answer_with_event(
                        answer.answer_id, prefix, AnswerTerminal.PENDING.value, terminal
                    )

                await asyncio.shield(finalize_cancelled())
            raise
        except Exception as error:
            import logging

            logging.getLogger("qa_service.answers").warning(
                "answer %s failed before a terminal event: %s",
                answer.answer_id,
                type(error).__name__,
            )
            await self._record_trace(
                answer.answer_id,
                "terminal",
                outcome="failed",
                details={"reason_code": _error_code(error)},
                payload={"exception_class": type(error).__name__},
            )
            _log_generator_diagnostics(answer.answer_id, error, events)
            # A provider/evidence/binding failure must still end the stream;
            # otherwise the answer row and every SSE client hang forever.
            interrupted = self._with_verified_prefix(scoped, events).model_copy(
                update={
                    "resolved_scope": selected.scope,
                    "binding": binding,
                    "status": AnswerTerminal.FAILED,
                    "error_code": _error_code(error),
                }
            )
            await self._finish_model_call(call_id, failed=True)
            call_finished = True
            if terminal_final is not None:
                # A terminal row landed, but the stream broke afterwards. The
                # row and its event were already committed together.
                return terminal_final
            return await self._finish_with_terminal_event(
                interrupted,
                reason="answer_execution_failed",
                binding_id=binding.binding_id,
                scope_revision=pinned.scope_revision,
                inference_revision=pinned.inference_revision,
                scope_id=selected.scope.scope_id,
                incomplete=any(item.event == "answer.delta" for item in events),
            )
        finally:
            failed = not any(
                event.event in {"answer.completed", "answer.refused"} for event in events
            )
            if not call_finished:
                await self._finish_model_call(
                    call_id,
                    failed=failed,
                    cancelled=cancelled,
                    output_tokens=sum(
                        len(getattr(event.data, "text", ""))
                        for event in events
                        if event.event == "answer.delta"
                    ),
                )
        completed = [event for event in events if event.event == "answer.completed"]
        refused = [event for event in events if event.event == "answer.refused"]
        if terminal_final is not None:
            # The row was already finalized before its terminal event was read.
            finalized = terminal_final
        elif completed:
            final = completed[-1].data.answer
        elif refused:
            final = scoped.model_copy(
                update={
                    "status": AnswerTerminal.REFUSED,
                    "refusal_reason": getattr(refused[-1].data, "reason", None),
                }
            )
        else:
            final = scoped.model_copy(
                update={
                    "status": AnswerTerminal.FAILED,
                    # The event reason is the frozen category; the row keeps a
                    # domain error code only when the failure path knew one.
                    "error_code": "answer_execution_failed",
                }
            )
        if terminal_final is None:
            finalized = await self._repository.finalize_answer(
                answer.answer_id, final, AnswerTerminal.PENDING.value
            )
        if (
            finalized.status == AnswerTerminal.COMPLETED
            and not segment_recorded
            and finalized.answer_mode not in {"source_only", "partial"}
        ):
            # Record the segment so a later turn in the same scope can load this
            # answer as PinnedTurn history. Keep the scope/binding this run
            # pinned: a generator event's answer payload need not carry them.
            await self._repository.set_answer_segment(
                answer.answer_id,
                segment_id,
                selected.scope,
                finalized.model_copy(
                    update={
                        "resolved_scope": selected.scope,
                        "binding": finalized.binding or binding,
                    }
                ),
            )
        return finalized

    async def _history_policy(self, session_id: str, scope_revision: int) -> HistoryPolicy:
        try:
            session = await self._repository.get_session(session_id)
        except NotFound:
            return HistoryPolicy.RESET_ON_SCOPE_CHANGE
        if session.scope_revision == scope_revision:
            return session.history_policy
        return HistoryPolicy.RESET_ON_SCOPE_CHANGE

    async def _followup_history(
        self,
        question: str,
        previous: list[tuple[Answer, Turn, int, int]],
        pinned: PinnedRequestContext,
        policy: HistoryPolicy,
    ) -> tuple[list[dict[str, str]], str | None]:
        """Collect resolution context before routing, using only authorized versions."""
        selection = pinned.effective_selection.selection
        inference = pinned.effective_inference
        access = pinned.access
        history: list[dict[str, str]] = []
        anchor: str | None = None
        versions: dict[tuple[tuple[str, str | None], ...], ResolvedScope | None] = {}
        references_answer = bool(_ANSWER_REFERENCE.search(question))
        for earlier, turn, scope_revision, inference_revision in reversed(previous):
            if (
                not 0 < len(earlier.question) <= 360
                or not self._answer_authorized(earlier, access)
                or inference_revision != pinned.inference_revision
                or earlier.effective_inference is None
                or earlier.effective_inference.selection != inference.selection
                or earlier.effective_inference.profile_revision != inference.profile_revision
            ):
                continue
            same_selection = (
                scope_revision == pinned.scope_revision
                and earlier.requested_selection == selection
            )
            if not same_selection and (
                policy != HistoryPolicy.CARRY_USER_QUESTIONS or earlier.resolved_scope is None
            ):
                continue
            entry = {"question": earlier.question}
            if not same_selection:
                history.append(entry)
                continue
            if isinstance(selection, ExplicitSelection):
                targets = selection.targets
            elif earlier.resolved_scope is not None:
                targets = [
                    KBTarget(kb_id=target.kb_id) for target in earlier.resolved_scope.targets
                ]
            else:
                continue
            if set(target.kb_id for target in targets) - set(access.kb_ids):
                continue
            key = tuple((target.kb_id, target.version_id) for target in targets)
            if key not in versions:
                try:
                    versions[key] = await self._snapshot_reader.resolve_many(targets, access)
                except (NotFound, ResourceGone, Conflict, PermissionDenied):
                    versions[key] = None
            current = versions[key]
            if current is None:
                continue
            former = earlier.resolved_scope
            if former is None and any(target.version_id is None for target in targets):
                continue
            segment = _segment_id(former or current)
            same_snapshot = (
                segment == _segment_id(current) and (anchor is None or anchor == segment)
            )
            if not same_snapshot and policy != HistoryPolicy.CARRY_USER_QUESTIONS:
                continue
            if same_snapshot:
                anchor = segment
                if references_answer and isinstance(turn, PinnedTurn) and turn.answer_text:
                    entry["verified_answer"] = turn.answer_text[:240]
            history.append(entry)
        return list(reversed(history)), anchor

    @staticmethod
    def _unanswered_issue(answer: Answer) -> dict | None:
        """Describe a verified coverage gap for the terminal transaction."""
        from qa_contracts.operations import FeedbackSource

        if answer.status == AnswerTerminal.REFUSED:
            source = FeedbackSource.REFUSED_ANSWER
            reason = answer.refusal_reason or "refused"
        elif answer.status == AnswerTerminal.COMPLETED and (
            answer.answer_mode == "source_only"
            or (answer.answer_mode == "partial" and answer.unanswered_facets)
        ):
            source = FeedbackSource.UNANSWERED_ANSWER
            reason = "source_only" if answer.answer_mode == "source_only" else "unanswered_facets"
        else:
            return None
        return {
            "issue_id": f"issue_{uuid.uuid4().hex}",
            "question": answer.question,
            "source": source,
            "reason": reason,
        }

    @staticmethod
    def _terminal_answer(answer: Answer, event: object) -> Answer:
        """Map one terminal event to the durable answer row it describes."""
        name = getattr(event, "event", "")
        data = getattr(event, "data", None)
        if name == "answer.completed" and data is not None:
            return data.answer
        saved = getattr(data, "answer", None)
        if isinstance(saved, Answer):
            return saved
        if name == "answer.refused":
            return answer.model_copy(
                update={
                    "status": AnswerTerminal.REFUSED,
                    "refusal_reason": getattr(data, "reason", None),
                }
            )
        if name == "answer.cancelled":
            return answer.model_copy(
                update={
                    "status": AnswerTerminal.CANCELLED,
                    "refusal_reason": "cancelled",
                }
            )
        return answer.model_copy(
            update={
                "status": AnswerTerminal.FAILED,
                "error_code": "answer_execution_failed",
                "incomplete": getattr(data, "incomplete", False),
            }
        )

    @staticmethod
    def _with_verified_prefix(answer: Answer, events: list) -> Answer:
        """Rebuild only persisted, verified deltas when the consumer is interrupted."""
        from qa_contracts.answers import AnswerPoint

        text = []
        points = []
        ready = {}
        sources = list(answer.source_evidence)
        binding = answer.binding
        scope = answer.resolved_scope
        selection = answer.selection_result
        for event in events:
            name, data = event.event, event.data
            if name == "inference.bound":
                binding = data.binding
            elif name == "selection.resolved":
                scope, selection = data.resolved_scope, data.result
            elif name == "retrieval.completed":
                sources = list(getattr(data, "source_evidence", [])) or sources
            elif name == "citation.ready":
                ready[data.citation.citation_id] = data.citation
            elif name == "answer.delta":
                text.append(data.text)
                points.append(
                    AnswerPoint(
                        point_id=getattr(data, "point_id", None) or data.sentence_id,
                        text=data.text,
                        citation_ids=data.citation_ids,
                    )
                )
        if not text:
            return answer.model_copy(
                update={
                    "source_evidence": sources,
                    "binding": binding,
                    "resolved_scope": scope,
                    "selection_result": selection,
                }
            )
        used = {citation for point in points for citation in point.citation_ids}
        sources = [
            source.model_copy(
                update={"selected": True, "selection_reason": "verified_before_interruption"}
            )
            if source.citation.chunk_id in used
            else source
            for source in sources
        ]
        return answer.model_copy(
            update={
                "text": "".join(text),
                "answer_points": points,
                "citations": [ready[citation] for citation in ready if citation in used],
                "source_evidence": sources,
                "incomplete": True,
                "binding": binding,
                "resolved_scope": scope,
                "selection_result": selection,
                "trace_id": answer.trace_id or answer.answer_id,
            }
        )

    async def _finish_with_terminal_event(
        self,
        answer: Answer,
        *,
        reason: str,
        binding_id: str | None,
        scope_revision: int,
        inference_revision: int,
        scope_id: str | None,
        incomplete: bool = False,
    ) -> Answer:
        """Commit a service-owned terminal event with its corresponding answer snapshot."""
        from qa_contracts.answers import (
            AnswerFailedData,
            AnswerFailedV2,
            AnswerRefusedData,
            AnswerRefusedV2,
        )

        existing = await self._repository.read_events(answer.answer_id, 0, 1000)
        seq = (existing[-1].seq if existing else 0) + 1
        if answer.status == AnswerTerminal.REFUSED:
            event = AnswerRefusedV2(
                answer_id=answer.answer_id,
                session_id=answer.session_id,
                seq=seq,
                scope_revision=scope_revision,
                inference_revision=inference_revision,
                binding_id=binding_id,
                scope_id=scope_id,
                data=AnswerRefusedData(reason=reason),
            )
        else:
            event = AnswerFailedV2(
                answer_id=answer.answer_id,
                session_id=answer.session_id,
                seq=seq,
                scope_revision=scope_revision,
                inference_revision=inference_revision,
                binding_id=binding_id,
                scope_id=scope_id,
                data=AnswerFailedData(reason=reason, incomplete=incomplete),
            )
        return await self._repository.finalize_answer_with_event(
            answer.answer_id, answer, AnswerTerminal.PENDING.value, event,
            unanswered_issue=self._unanswered_issue(answer),
        )

    async def _fail_before_loop(self, answer: Answer, error: Exception) -> Answer:
        """Turn a pre-generation failure into a durable, honest terminal state.

        Nothing retries a pending answer in the background, so leaving it
        ``pending`` after ``execute`` gave up would hang every SSE client
        forever. The failure keeps the domain error code when the error has one.
        """
        import logging

        frames = traceback.extract_tb(error.__traceback__, limit=-1)
        location = f"{Path(frames[0].filename).name}:{frames[0].lineno}" if frames else "unknown"
        logging.getLogger("qa_service.answers").warning(
            "answer %s failed before generation at %s: %s",
            answer.answer_id, location, type(error).__name__,
        )
        await self._record_trace(
            answer.answer_id,
            "terminal",
            outcome="failed",
            details={"reason_code": _error_code(error)},
            payload={"exception_class": type(error).__name__},
        )
        interrupted = answer.model_copy(
            update={
                "status": AnswerTerminal.FAILED,
                "error_code": _error_code(error),
            }
        )
        execution: dict = {}
        try:
            execution = await self._repository.answer_execution(answer.answer_id)
        except Exception:
            execution = {}
        from qa_contracts.answers import AnswerFailedData, AnswerFailedV2

        existing = await self._repository.read_events(answer.answer_id, 0, 1000)
        event = AnswerFailedV2(
            answer_id=answer.answer_id,
            session_id=answer.session_id,
            seq=(existing[-1].seq if existing else 0) + 1,
            scope_revision=int(execution.get("scope_revision") or 0),
            inference_revision=int(execution.get("inference_revision") or 0),
            binding_id=execution.get("binding_id"),
            scope_id=None,
            data=AnswerFailedData(
                reason=_error_code(error),
                incomplete=False,
            ),
        )
        return await self._repository.finalize_answer_with_event(
            answer.answer_id, interrupted, AnswerTerminal.PENDING.value, event
        )

    async def _binding_for(self, execution: dict) -> InferenceBinding:
        if execution.get("binding_id") and self._model_service is not None:
            repository = getattr(self._model_service, "_repository", None)
            if repository is not None:
                return await repository.get_binding(execution["binding_id"])
        raise ProviderUnavailable("answer has no persisted inference binding")

    async def _answer_receipt(
        self, selected: object, binding: InferenceBinding, *, top_k: int, access: AccessScope
    ):
        """The same server-computed receipt for the answer leg."""
        from .receipts import build_receipt

        scope = getattr(selected, "scope", None)
        keyword_profile = getattr(self, "_keyword_profile", None)
        if scope is None or not keyword_profile:
            return None
        return build_receipt(
            keyword_profile=str(keyword_profile),
            top_k=top_k,
            scope=scope,
            binding=binding,
            search_scopes=await self._search_scopes_for(scope, access),
            retrieval_mode=self._retrieval_mode,
            retrieval_fetch_k=self._retrieval_fetch_k,
        )

    async def _with_receipt(
        self,
        result: SearchResult,
        selected: object,
        binding: InferenceBinding,
        top_k: int,
        access: AccessScope,
    ) -> SearchResult:
        """Attach the server-computed retrieval receipt to a search result.

        Everything in it comes from the assembled server state (actual scopes,
        pinned binding, configured profiles) — never from the request body.
        """
        from .receipts import attach_to_search, build_receipt

        scope = getattr(selected, "scope", None)
        keyword_profile = getattr(self, "_keyword_profile", None)
        if scope is None or not keyword_profile:
            return result
        receipt = build_receipt(
            keyword_profile=str(keyword_profile),
            top_k=top_k,
            scope=scope,
            binding=binding,
            search_scopes=await self._search_scopes_for(scope, access),
            retrieval_mode=self._retrieval_mode,
            retrieval_fetch_k=self._retrieval_fetch_k,
        )
        return attach_to_search(result, receipt)

    async def _search_scopes_for(self, scope: object, access: AccessScope) -> list:
        """Read the index profiles from the versions that were actually searched."""
        reader = self._snapshot_reader
        if reader is None:
            return []
        from qa_contracts.selection import PinnedKBTarget

        scopes: list = []
        for target in getattr(scope, "targets", []) or []:
            try:
                search_scope = await reader.search_scope(
                    PinnedKBTarget(kb_id=target.kb_id, version_id=target.version_id),
                    access,
                )
            except Exception:
                continue
            scopes.append(search_scope)
        return scopes

    async def search(
        self,
        request: SearchRequest,
        principal: Principal,
        access: AccessScope,
        *,
        binding: InferenceBinding | None = None,
    ) -> SearchResult:
        if self._qa is None:
            raise NotFound("qa service")
        if not isinstance(access, AccessScope):
            raise PermissionDenied("search")
        selection = request.selection or AutoSelectionFallback()
        inference = request.inference or InferenceSelection()
        self._require_inference_access(inference, access)
        if not access.kb_ids:
            return SearchResult(
                selection_result=SelectionResult(
                    status=SelectionStatus.NO_MATCH, mode="auto", reason="no authorized KB"
                ),
                hits=[],
            )
        pinned = PinnedRequestContext(
            principal_id=principal.principal_id,
            scope_revision=1,
            inference_revision=1,
            effective_selection=EffectiveSelection(selection=selection, source="request"),
            effective_inference=EffectiveInference(
                selection=inference,
                profile_revision="request",
                source="request",
            ),
            access=access,
        )
        if binding is None:
            # A vector-backed scope needs a pinned embedder even though search
            # does not generate; an empty binding would fail closed with
            # MODEL_CAPABILITY_MISSING instead of returning hits.
            binding = await self._search_binding(request, inference, access)
        prepare_selection = request.selection or selection
        prepared = await self._qa.prepare_selection(
            request.question,
            prepare_selection,
            RoutingContext(),
            access,
        )
        result, selected = await self._qa.select_and_retrieve(
            request.question,
            prepared,
            RoutingContext(),
            binding,
            access,
            top_k=request.top_k,
        )
        if result.status != SelectionStatus.RESOLVED or selected is None:
            return SearchResult(selection_result=result, hits=[])
        found = await self._qa.search_selected(request, pinned, selected, binding)
        return await self._with_receipt(found, selected, binding, request.top_k, access)


def _log_generator_diagnostics(answer_id: str, error: Exception, events: list) -> None:
    """Log only structural facts; full content belongs in the local trace recorder.

    The historical excerpt environment flag no longer prints raw model output.
    ``run.py --debug`` is the single launcher entry point for private payloads.
    """
    import logging

    reason = getattr(error, "reason", None)
    if reason != "generator_format_invalid":
        return
    delta_count = sum(1 for event in events if event.event == "answer.delta")
    logger = logging.getLogger("qa_service.answers")
    logger.warning(
        "generator_format_invalid answer=%s deltas=%d citations=%d shape=%s",
        answer_id,
        delta_count,
        sum(1 for event in events if event.event == "citation.ready"),
        getattr(error, "shape", None),
    )


def _error_code(error: Exception) -> str:
    """Surface the stable domain code; never invent an internal one."""
    code = getattr(error, "code", None)
    value = getattr(code, "value", None)
    if value:
        return str(value)
    # Pydantic validation errors and other pre-generation contract failures
    # used to collapse into the opaque ``answer_execution_failed``. Keep a
    # distinguishable code so operators can tell a configuration/policy fault
    # from a model failure.
    from pydantic import ValidationError

    if isinstance(error, ValidationError):
        return "PINNED_CONTEXT_INVALID"
    return "answer_execution_failed"


def _request_hash(request: SubmitAnswer) -> str:
    """Bind an answer idempotency key to the exact request it was used with.

    The session is deliberately absent: plan §5.2 requires the idempotency
    record to be read *before* a session is created, so a retry of ``/v1/ask``
    (which auto-creates a session) must hash identically. Reuse in a different
    named session is caught by comparing the recorded session id instead.
    """
    import hashlib
    import json

    payload = {
        "question": request.question,
        "selection": (request.selection.model_dump(mode="json") if request.selection else None),
        "inference": (request.inference.model_dump(mode="json") if request.inference else None),
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


def _carry_user_questions(
    turns: list,
    current_turns: list,
    segment_id: str,
    access: AccessScope,
    *,
    session_history_policy,
) -> list[str]:
    """Questions from *other* authorized segments, only under the carry policy.

    Plan §3.5: a scope change drops old answers, citations and KB references;
    an explicit ``carry_user_questions`` policy may still carry the user's own
    questions so a follow-up pronoun can be resolved. Fact retrieval always
    happens again in the current scope.
    """
    from qa_contracts.selection import HistoryPolicy

    if session_history_policy != HistoryPolicy.CARRY_USER_QUESTIONS:
        return []
    if not isinstance(access, AccessScope):
        return []
    current_ids = {turn.answer_id for turn in current_turns}
    granted = set(access.kb_ids)
    carried: list[str] = []
    for turn in turns:
        if not isinstance(turn, PinnedTurn) or turn.answer_id in current_ids:
            continue
        if turn.segment_id == segment_id or not turn.question.strip():
            continue
        if {target.kb_id for target in turn.resolved_scope.targets} - granted:
            continue
        carried.append(turn.question)
    return carried[-8:]


def _segment_id(scope) -> str:
    """Stable identity for one immutable scope.

    The prepared-selection id is random per request, so it cannot be used for
    history: two turns over the same pinned KB versions must land in the same
    segment. The scope content (kb + version pairs and policy) is the real key.
    """
    import hashlib
    import json

    payload = json.dumps(
        {
            "targets": sorted([[target.kb_id, target.version_id] for target in scope.targets]),
            "policy_version": scope.policy_version,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"segment_{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:32]}"


def AutoSelectionFallback():
    from qa_contracts.selection import AutoSelection

    return AutoSelection()
