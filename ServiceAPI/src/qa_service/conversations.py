"""Conversation orchestration for A1: durable sessions, answers and search."""

from __future__ import annotations

import asyncio
import uuid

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
)
from qa_contracts.errors import (
    Conflict,
    ModelCapabilityMissing,
    NotFound,
    PermissionDenied,
    ProviderUnavailable,
)
from qa_contracts.models import (
    EffectiveInference,
    InferenceBinding,
    InferenceSelection,
    SessionInference,
    UpdateSessionInference,
)
from qa_contracts.operations import AccessScope, Principal
from qa_contracts.selection import (
    EffectiveSelection,
    HistoryPolicy,
    RoutingContext,
    SelectionResult,
    SelectionStatus,
    SessionSelection,
    UpdateSessionSelection,
)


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
        return await resolver.resolve(citation, answer.resolved_scope, access)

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
            request.inference or InferenceSelection(),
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
        if inference.profile_id is None:
            # Distinguish the two operator states instead of one opaque 503:
            # (a) no runtime is configured at all, or (b) a runtime exists but
            # no inference profile was discovered/bound yet.
            if self._model_service is None:
                raise ProviderUnavailable(
                    "no model runtime is configured: start the service through"
                    " `python scripts/run.py up` (it loads .env and probes"
                    " http://127.0.0.1:11434), or export QA_RUNTIME_TARGETS and"
                    " QA_RUNTIME_ENDPOINTS before starting qa-api"
                )
            raise ProviderUnavailable(
                "no inference profile is configured: run model discovery"
                " (POST /v1/models/discovery, or the admin model page) and create"
                " an inference profile before asking questions"
            )
        if self._model_service is None:
            raise ProviderUnavailable(
                "no model runtime is configured: the selected inference profile"
                " cannot be used without a configured runtime; start through"
                " `python scripts/run.py up` or set QA_RUNTIME_TARGETS and"
                " QA_RUNTIME_ENDPOINTS"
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
                if inference.profile_id is None:
                    raise ProviderUnavailable(
                        "an inference profile is required for answer generation"
                    ) from None
                binding = await self._model_service.build_binding(
                    inference.profile_id, await self._active_scopes(access, selection)
                )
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
        profile_id = inference.profile_id
        if profile_id is None and self._model_service is not None:
            # Profiles live in the model repository, not the conversation one.
            repository = getattr(self._model_service, "_repository", None)
            if repository is not None:
                profiles = await repository.list_profiles(access)
                profile_id = profiles.items[0].profile_id if profiles.items else None
        if profile_id is not None and self._model_service is not None:
            return await self._model_service.build_binding(
                profile_id, await self._active_scopes(access, request.selection)
            )
        # Keyword-only snapshots need no roles; a vector-backed scope will fail
        # closed with MODEL_CAPABILITY_MISSING if no profile was configured.
        return InferenceBinding(binding_id=f"binding_{uuid.uuid4().hex}", policy=inference.policy)

    @staticmethod
    def _preflight_binding(
        inference: InferenceSelection,
        binding: InferenceBinding,
        access: AccessScope,
    ) -> InferenceBinding:
        """Fail closed at acceptance, before any 202 or background execution.

        Three things used to disagree only inside the background task, which
        surfaced every case as a generic ``answer_execution_failed``:

        1. the requested policy must be in the server-authorized set;
        2. the binding materialized by the profile must use the *requested*
           policy (a ``local_only`` request must never persist a ``configured``
           binding), and every role binding must agree;
        3. the QA-required roles must be present.

        Aligning (2) is safe because the profile's default policy is only a
        default: the caller already passed the server's policy check in (1).
        """
        from qa_contracts.models import ExecutionLocation, InferencePolicy, ModelRole

        allowed = set(getattr(access, "allowed_policies", []) or [])
        if inference.policy not in allowed:
            # Reject at acceptance with a stable, actionable code. Accepting
            # first and failing in the background produced exactly the opaque
            # ``answer_execution_failed`` operators reported; the background
            # ``_fail_before_loop`` remains as the race-condition backstop.
            raise PermissionDenied(
                f"inference policy {inference.policy.value} is not allowed"
                f" (server grants: {', '.join(sorted(p.value for p in allowed)) or 'none'})"
            )
        if binding.policy != inference.policy:
            if inference.policy == InferencePolicy.LOCAL_ONLY and any(
                bound.location != ExecutionLocation.LOCAL for bound in binding.roles
            ):
                raise PermissionDenied("a local_only request cannot bind a remote model")
            binding = binding.model_copy(
                update={
                    "roles": [
                        bound.model_copy(update={"policy": inference.policy})
                        for bound in binding.roles
                    ],
                    "policy": inference.policy,
                }
            )
        missing = [
            role.value
            for role in (ModelRole.GENERATOR,)
            if not any(bound.role == role for bound in binding.roles)
        ]
        if missing:
            raise ModelCapabilityMissing(",".join(missing))
        return binding

    def start(self, answer_id: str, access: AccessScope) -> None:
        """Run a pending answer in the background; safe to call once per answer."""
        if answer_id in self._tasks and not self._tasks[answer_id].done():
            return
        task = asyncio.create_task(self._run(answer_id, access))
        self._tasks[answer_id] = task

        def _forget(_task: asyncio.Task) -> None:
            self._tasks.pop(answer_id, None)

        task.add_done_callback(_forget)

    async def _run(self, answer_id: str, access: AccessScope) -> None:
        try:
            await self.execute(answer_id, access=access)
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
            return await self._execute_pending(answer, access=access)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            return await self._fail_before_loop(answer, error)

    async def _execute_pending(self, answer: Answer, *, access: AccessScope | None) -> Answer:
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
        # C1: rewrite BEFORE selection. A pronoun-only follow-up has no catalog
        # overlap, so selecting on the raw question would refuse before the
        # rewriter ever ran. Authorization still comes from the selection and
        # access scope, never from the question text.
        history_turns = await self._repository.list_turns(answer.session_id)
        rewrite = getattr(self._qa, "rewrite_question", None)
        # A rewriter is an optional enhancement. The default deployment has no
        # REWRITER role at all, and requiring one would fail every answer.
        from qa_contracts.models import ModelRole as _RewriterRole

        has_rewriter = any(
            getattr(bound, "role", None) == _RewriterRole.REWRITER for bound in binding.roles
        )
        retrieval_question: str | None = None
        selection_question = answer.question
        if rewrite is not None and has_rewriter:
            stub = GenerationRequest(
                generation_id=f"generation_{uuid.uuid4().hex}",
                answer_id=answer.answer_id,
                session_id=answer.session_id,
                scope_revision=execution["scope_revision"],
                inference_revision=execution["inference_revision"],
                binding_id=binding.binding_id,
                question=answer.question,
                prompt="pending",
            )
            try:
                candidate = await rewrite(answer.question, history_turns, binding, stub)
            except ValueError as error:
                # A blank/garbled rewrite is an optional-enhancement failure;
                # real model/protocol errors still propagate.
                if "empty query" not in str(error):
                    raise
                candidate = answer.question
            if candidate.strip() and candidate.strip() != answer.question.strip():
                selection_question = candidate.strip()
                retrieval_question = selection_question
        await self._record_trace(
            answer_id,
            "query.rewrite",
            details={"changed": selection_question != answer.question},
            payload={
                "original_question": answer.question,
                "retrieval_question": selection_question,
            },
        )
        prepared = await self._qa.prepare_selection(
            selection_question,
            pinned.effective_selection.selection,
            RoutingContext(),
            frozen_access,
        )
        result, selected = await self._qa.select_and_retrieve(
            selection_question,
            prepared,
            RoutingContext(),
            binding,
            frozen_access,
            top_k=self._candidate_pool_k,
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
            finalized = await self._repository.finalize_answer(
                answer.answer_id, final, AnswerTerminal.PENDING.value
            )
            await self._append_terminal(
                answer,
                "answer.refused",
                reason=result.status.value,
                binding_id=binding.binding_id,
                scope_revision=pinned.scope_revision,
                inference_revision=pinned.inference_revision,
                scope_id=None,
            )
            return finalized
        segment_id = _segment_id(selected.scope)
        turns = await self._repository.list_turns(answer.session_id)
        # Each ResolvedScope carries a fresh resolved_at, so compare the pinned
        # targets (and policy) rather than whole-model equality; otherwise even
        # a turn from the same segment is rejected by PinnedAnswerContext.
        pinned_turns = [
            turn
            for turn in turns
            if isinstance(turn, PinnedTurn)
            and turn.segment_id == segment_id
            and turn.answer_id != answer.answer_id
            and turn.resolved_scope.targets == selected.scope.targets
            and turn.resolved_scope.policy_version == selected.scope.policy_version
        ]
        # PinnedAnswerCall requires the call scope and every history turn to be
        # the same object value, and each ResolvedScope has its own resolved_at.
        # Adopt the earliest turn's scope for this call so both sides match.
        call_scope = pinned_turns[0].resolved_scope if pinned_turns else selected.scope
        selected = SelectedRetrieval(
            # The caller identity is the user's question; the rewritten text is
            # only the retrieval query, passed separately to the core.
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
            carry_user_questions=_carry_user_questions(
                turns,
                pinned_turns,
                segment_id,
                frozen_access,
                session_history_policy=await self._history_policy(answer.session_id),
            ),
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
                        unanswered_issue=(
                            self._unanswered_issue(scoped)
                            if event.event == "answer.refused"
                            else None
                        ),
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
            finalized = await self._repository.finalize_answer(
                answer.answer_id, interrupted, AnswerTerminal.PENDING.value
            )
            # Finalize before the event so a client that sees the terminal event
            # can read the row without a pending race.
            await self._append_terminal(
                interrupted,
                "answer.failed",
                reason="answer_execution_failed",
                binding_id=binding.binding_id,
                scope_revision=pinned.scope_revision,
                inference_revision=pinned.inference_revision,
                scope_id=selected.scope.scope_id,
                incomplete=any(item.event == "answer.delta" for item in events),
            )
            return finalized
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

    async def _history_policy(self, session_id: str):
        """The session's current history policy; defaults to the safe reset."""
        from qa_contracts.selection import HistoryPolicy

        try:
            session = await self._repository.get_session(session_id)
        except NotFound:
            return HistoryPolicy.RESET_ON_SCOPE_CHANGE
        return session.history_policy

    @staticmethod
    def _unanswered_issue(answer: Answer) -> dict:
        """The issue metadata for a question the system could not answer.

        The terminal row and this issue are written in one transaction and
        keyed by ``answer_id``; a replayed event or a worker restart therefore
        cannot create a second issue. ``source=refused_answer`` records that no
        user action produced it.
        """
        from qa_contracts.operations import FeedbackSource

        return {
            "issue_id": f"issue_{uuid.uuid4().hex}",
            "question": answer.question,
            "source": FeedbackSource.REFUSED_ANSWER,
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

    async def _append_terminal(
        self,
        answer: Answer,
        event_name: str,
        *,
        reason: str,
        binding_id: str | None,
        scope_revision: int,
        inference_revision: int,
        scope_id: str | None,
        incomplete: bool = False,
    ) -> None:
        """Persist one terminal v2 event for a path that produced no generator events."""
        from qa_contracts.answers import (
            AnswerFailedData,
            AnswerFailedV2,
            AnswerRefusedData,
            AnswerRefusedV2,
        )

        existing = await self._repository.read_events(answer.answer_id, 0, 1000)
        seq = (existing[-1].seq if existing else 0) + 1
        if event_name == "answer.refused":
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
        await self._repository.append_event(answer.answer_id, event)

    async def _fail_before_loop(self, answer: Answer, error: Exception) -> Answer:
        """Turn a pre-generation failure into a durable, honest terminal state.

        Nothing retries a pending answer in the background, so leaving it
        ``pending`` after ``execute`` gave up would hang every SSE client
        forever. The failure keeps the domain error code when the error has one.
        """
        import logging

        from qa_contracts.errors import APIError

        logging.getLogger("qa_service.answers").warning(
            "answer %s failed before generation: %s", answer.answer_id, type(error).__name__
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
                reason=(
                    error.message if isinstance(error, APIError) else "answer_execution_failed"
                ),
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
            vector_scopes=await self._vector_scopes_for(scope, access),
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
            vector_scopes=await self._vector_scopes_for(scope, access),
            retrieval_mode=self._retrieval_mode,
            retrieval_fetch_k=self._retrieval_fetch_k,
        )
        return attach_to_search(result, receipt)

    async def _vector_scopes_for(self, scope: object, access: AccessScope) -> list:
        """SearchScopes with a real vector index among the pinned targets.

        The snapshot reader is the same authority retrieval used; a scope with
        no ``vector_index_ref`` is keyword-only and contributes no fingerprint.
        """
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
            if getattr(search_scope, "vector_index_ref", None) is not None:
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
        if not access.kb_ids:
            return SearchResult(
                selection_result=SelectionResult(
                    status=SelectionStatus.NO_MATCH, mode="auto", reason="no authorized KB"
                ),
                hits=[],
            )
        selection = request.selection or AutoSelectionFallback()
        inference = request.inference or InferenceSelection()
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
