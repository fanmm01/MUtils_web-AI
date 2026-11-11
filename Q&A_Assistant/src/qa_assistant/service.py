"""Provider-independent Q&A orchestration over frozen contracts."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from qa_contracts.answers import (
    Answer,
    AnswerAcceptedV2,
    AnswerCancelledData,
    AnswerCancelledV2,
    AnswerCompletedData,
    AnswerCompletedV2,
    AnswerDeltaData,
    AnswerDeltaV2,
    AnswerEvent,
    AnswerEventV2,
    AnswerFailedData,
    AnswerFailedV2,
    AnswerRefusedData,
    AnswerRefusedV2,
    AnswerTerminal,
    CitationReadyData,
    CitationReadyV2,
    GenerationRequest,
    Hit,
    InferenceBoundData,
    InferenceBoundV2,
    PinnedAnswerCall,
    PinnedAnswerContext,
    PinnedRequestContext,
    PinnedSearchCall,
    RetrievalCompletedData,
    RetrievalCompletedV2,
    SearchRequest,
    SearchResult,
    SelectionResolvedData,
    SelectionResolvedV2,
    validate_answer_event_sequence_v2,
)
from qa_contracts.errors import EvidenceInsufficient, FeatureNotImplemented, ValidationFailed
from qa_contracts.models import InferenceBinding, ModelRole
from qa_contracts.ports import EvidenceGuardPort, RevisionEvidenceReader
from qa_contracts.selection import (
    PreparedSelection,
    ResolvedScope,
    RetrievalSelection,
    RoutingContext,
    SelectionResult,
    SelectionStatus,
)

from .generation import GroundedGenerator
from .model_binding import InferenceBindingValidator
from .prompts import build_rewrite_prompt
from .selection_retrieval import SelectedRetrieval


def _effective_retrieval_query(question: str, retrieval_query: str | None) -> str:
    """The text actually searched; a blank rewrite is a validation error."""
    if retrieval_query is None:
        return question
    if not isinstance(retrieval_query, str) or not retrieval_query.strip():
        raise ValidationFailed()
    return retrieval_query.strip()


class QAService:
    """Typed facade with no HTTP, persistence, or concrete runtime imports."""

    def __init__(
        self,
        *,
        router: object,
        retriever: object,
        context_builder: object,
        evidence_guard: object,
        generator: object,
        evidence_reader: RevisionEvidenceReader | None = None,
        top_k: int = 10,
    ) -> None:
        if top_k < 1:
            raise ValueError("top_k must be positive")
        self._router = router
        self._retriever = retriever
        self._context_builder = context_builder
        self._evidence_guard = evidence_guard
        self._generator = generator
        self._evidence_reader = evidence_reader
        self._top_k = top_k
        self._binding_validator = InferenceBindingValidator()

    async def prepare_selection(
        self,
        query: str,
        selection: RetrievalSelection,
        context: RoutingContext,
        access,
    ) -> PreparedSelection:
        return await self._router.prepare(query, selection, context, access)

    async def rewrite_question(
        self,
        question: str,
        turns: list,
        binding: InferenceBinding,
        generation: GenerationRequest,
    ) -> str:
        """Turn a follow-up into a standalone query *before* any selection.

        Selection must run on the rewritten question: "它怎么用？" has no catalog
        overlap, so selecting first would refuse before a rewrite ever happens.
        This deliberately needs no ``ResolvedScope`` (none exists yet).
        """
        if not isinstance(question, str) or not question.strip():
            raise ValidationFailed()
        rewriter = getattr(self._context_builder, "rewriter", None)
        if rewriter is None:
            rewriter = getattr(self._context_builder, "_rewriter", None)
        if rewriter is None:
            return question
        role_binding = binding.require_role(ModelRole.REWRITER)
        prompt = build_rewrite_prompt(question, turns)
        request = generation.model_copy(
            update={"question": question, "prompt": prompt}
        )
        fragments = []
        async for fragment in rewriter.stream(request, role_binding):
            fragments.append(fragment.text)
        rewritten = "".join(fragments).strip()
        # An empty rewrite falls back to the original question rather than
        # failing an otherwise answerable turn.
        return rewritten or question

    async def rewrite_for_retrieval(
        self,
        call: PinnedAnswerCall,
        turns: list,
    ) -> str:
        """Rewrite the retrieval query while keeping the pinned user question.

        The rewritten text is only used to search; ``call.generation.question``
        stays the immutable user question for evidence checks, prompts and the
        final answer, so a rewriter can never change what was asked.
        """
        method = getattr(self._context_builder, "rewrite_pinned", None)
        if method is None:
            return call.generation.question
        rewritten = await method(
            call.generation.question, turns, call.binding, call
        )
        if not isinstance(rewritten, str) or not rewritten.strip():
            raise ValueError("query rewriter returned an empty query")
        if rewritten.strip() == call.generation.question.strip():
            return call.generation.question
        return rewritten.strip()

    async def select(
        self,
        query: str,
        prepared: PreparedSelection,
        context: RoutingContext,
        binding: InferenceBinding,
    ) -> SelectionResult:
        return await self._router.select(query, prepared, context, binding)

    async def select_and_retrieve(
        self,
        query: str,
        prepared: PreparedSelection,
        context: RoutingContext,
        binding: InferenceBinding,
        access,
        *,
        top_k: int | None = None,
        retrieval_query: str | None = None,
    ) -> tuple[SelectionResult, SelectedRetrieval | None]:
        """Select once and retrieve the final scope once for later search/answer.

        ``retrieval_query`` lets a caller search with a rewritten query while
        ``query`` still identifies the prepared selection and stays the
        returned ``SelectedRetrieval.question``. Default ``None`` keeps the
        original behaviour exactly.
        """
        limit = self._top_k if top_k is None else top_k
        if limit < 1:
            raise ValidationFailed()
        effective_query = _effective_retrieval_query(query, retrieval_query)
        self._binding_validator.validate(binding)
        result, candidate_hits = await self._router.select_with_candidates(
            query,
            prepared,
            context,
            binding,
            full_retrieval_top_k=limit,
            retrieval_query=effective_query,
        )
        if result.status != SelectionStatus.RESOLVED:
            return result, None
        if candidate_hits is not None:
            # Each KB was retrieved once; merging is the federated retriever's
            # job so scores are one comparable text metric and the global top_k
            # is honoured. Concatenating per-KB lists would leak KB order and
            # return up to ``len(targets) * top_k`` hits.
            per_kb = {
                target.kb_id: list(candidate_hits[target.kb_id])
                for target in result.targets
            }
            scope = ResolvedScope(
                scope_id=prepared.prepared_id,
                targets=result.targets,
                policy_version=result.policy_version,
            )
            merge = getattr(self._retriever, "merge", None)
            if merge is not None:
                hits = await merge(effective_query, per_kb, limit, binding)
            else:
                hits = self._retriever.deduplicate(
                    [hit for hits_for_kb in per_kb.values() for hit in hits_for_kb]
                )[:limit]
        else:
            scope = ResolvedScope(
                scope_id=prepared.prepared_id,
                targets=result.targets,
                policy_version=result.policy_version,
            )
            hits = await self._retriever.retrieve(
                effective_query,
                scope,
                binding,
                limit,
                access=access,
                resolved_scope=scope,
                evidence_reader=self._evidence_reader,
            )
        # The returned retrieval is identified by the original question, so a
        # rewritten search string never changes what the answer is about.
        return result, SelectedRetrieval(
            question=query,
            scope=scope,
            binding_id=binding.binding_id,
            hits=tuple(hits),
        )

    async def search_selected(
        self,
        request: SearchRequest,
        context: PinnedRequestContext,
        selected: SelectedRetrieval,
        binding: InferenceBinding,
        *,
        retrieval_query: str | None = None,
    ) -> SearchResult:
        """Re-search a pinned scope; ``retrieval_query`` may be a rewrite.

        Only the search text changes: ``request.question`` still identifies the
        selected retrieval, matches ``SelectedRetrieval.question``, and is what
        the caller sees as the search identity.
        """
        if not isinstance(request, SearchRequest) or not isinstance(selected, SelectedRetrieval):
            raise ValidationFailed()
        effective = _effective_retrieval_query(request.question, retrieval_query)
        PinnedSearchCall(
            request=request,
            context=context,
            resolved_scope=selected.scope,
            binding=binding,
        )
        selected.validate_for(
            request.question,
            selected.scope,
            binding.binding_id,
            context.access.kb_ids,
        )
        self._binding_validator.validate(binding)
        result = SelectionResult(
            status=SelectionStatus.RESOLVED,
            mode=context.effective_selection.selection.mode,
            targets=selected.scope.targets,
            reason="search reused one complete selected retrieval",
            policy_version=selected.scope.policy_version,
        )
        if effective != request.question:
            # The caller asked to re-check different text on the same scope, so
            # the pre-fetched candidate hits cannot be reused for this query.
            hits = await self._retriever.retrieve(
                effective,
                selected.scope,
                binding,
                request.top_k,
                access=context.access,
                resolved_scope=selected.scope,
                evidence_reader=self._evidence_reader,
            )
        else:
            hits = list(selected.hits)
        return SearchResult(
            selection_result=result,
            resolved_scope=selected.scope,
            hits=list(hits),
            binding_id=binding.binding_id,
        )

    async def search(
        self,
        request: SearchRequest,
        context: PinnedRequestContext,
        scope: ResolvedScope,
        binding: InferenceBinding,
        *,
        retrieval_query: str | None = None,
    ) -> SearchResult:
        if not isinstance(request, SearchRequest) or not isinstance(scope, ResolvedScope):
            raise ValidationFailed()
        effective = _effective_retrieval_query(request.question, retrieval_query)
        call = PinnedSearchCall(
            request=request, context=context, resolved_scope=scope, binding=binding
        )
        self._binding_validator.validate(call.binding)
        if call.binding.policy != call.context.effective_inference.selection.policy:
            raise ValidationFailed()
        hits = await self._retriever.retrieve(
            effective,
            call.resolved_scope,
            call.binding,
            request.top_k,
            access=call.context.access,
            resolved_scope=call.resolved_scope,
            evidence_reader=self._evidence_reader,
        )
        result = SelectionResult(
            status=SelectionStatus.RESOLVED,
            mode=call.context.effective_selection.selection.mode,
            targets=call.resolved_scope.targets,
            reason="search used the caller-pinned authorized scope",
            policy_version=call.resolved_scope.policy_version,
        )
        return SearchResult(
            selection_result=result,
            resolved_scope=call.resolved_scope,
            hits=hits,
            binding_id=call.binding.binding_id,
        )

    def answer(
        self,
        request: GenerationRequest,
        context: PinnedAnswerContext,
        pinned: PinnedRequestContext,
        scope: ResolvedScope,
        binding: InferenceBinding,
    ) -> AsyncIterator[AnswerEvent | AnswerEventV2]:
        if "answer_id" not in PinnedAnswerContext.model_fields:
            raise FeatureNotImplemented("pinned answer context lacks answer identity")
        if "question" not in GenerationRequest.model_fields:
            raise FeatureNotImplemented("pinned answer generation lacks the current user question")
        call = PinnedAnswerCall(
            generation=request,
            context=context,
            request=pinned,
            resolved_scope=scope,
            binding=binding,
        )
        return self._answer_call(call)

    def answer_selected(
        self,
        request: GenerationRequest,
        context: PinnedAnswerContext,
        pinned: PinnedRequestContext,
        binding: InferenceBinding,
        selected: SelectedRetrieval,
        *,
        retrieval_question: str | None = None,
    ) -> AsyncIterator[AnswerEvent | AnswerEventV2]:
        if not isinstance(selected, SelectedRetrieval):
            raise ValidationFailed()
        pinned.assert_scope_authorized(selected.scope)
        selected.validate_for(
            request.question,
            selected.scope,
            binding.binding_id,
            pinned.access.kb_ids,
        )
        call = PinnedAnswerCall(
            generation=request,
            context=context,
            request=pinned,
            resolved_scope=selected.scope,
            binding=binding,
        )
        return self._answer_call(
            call, selected_hits=selected.hits, retrieval_question=retrieval_question
        )

    async def _answer_call(
        self,
        call: PinnedAnswerCall,
        *,
        selected_hits: tuple[Hit, ...] | None = None,
        retrieval_question: str | None = None,
    ) -> AsyncIterator[AnswerEvent | AnswerEventV2]:
        """One grounded answer. ``retrieval_question`` may be a rewritten query.

        The pinned ``call.generation.question`` remains the record of what was
        asked (event identity, prompt, final answer); only retrieval and the
        evidence-sufficiency check may use the rewritten string. Otherwise a
        pure anaphoric question ("它呢?") could never find its evidence.
        """
        evidence_question = retrieval_question or call.generation.question
        seq = 0
        events: list[AnswerEventV2] = []
        retrieved_chunk_ids: set[str] = set()
        active_binding_id: str | None = None
        active_scope_id: str | None = None

        def emit(event_type, *, binding_id, scope_id, data):
            nonlocal seq
            seq += 1
            event = event_type(
                answer_id=call.context.answer_id,
                session_id=call.context.session_id,
                seq=seq,
                scope_revision=call.request.scope_revision,
                inference_revision=call.request.inference_revision,
                binding_id=binding_id,
                scope_id=scope_id,
                data=data,
            )
            events.append(event)
            return event

        try:
            yield emit(AnswerAcceptedV2, binding_id=None, scope_id=None, data={})
            self._binding_validator.validate(call.binding)
            if self._evidence_reader is None:
                raise FeatureNotImplemented("authorized revision evidence reader")
            if not isinstance(self._evidence_guard, EvidenceGuardPort):
                raise FeatureNotImplemented("frozen evidence guard port")
            support_binding = self._binding_validator.require_role(
                call.binding, ModelRole.SUPPORT_CHECKER
            )
            generator_binding = self._binding_validator.require_role(
                call.binding, ModelRole.GENERATOR
            )
            active_binding_id = call.binding.binding_id
            yield emit(
                InferenceBoundV2,
                binding_id=call.binding.binding_id,
                scope_id=None,
                data=InferenceBoundData(binding=call.binding),
            )
            selection = SelectionResult(
                status=SelectionStatus.RESOLVED,
                mode=call.request.effective_selection.selection.mode,
                targets=call.resolved_scope.targets,
                reason="answer used the caller-pinned authorized scope",
                policy_version=call.resolved_scope.policy_version,
            )
            active_scope_id = call.resolved_scope.scope_id
            yield emit(
                SelectionResolvedV2,
                binding_id=call.binding.binding_id,
                scope_id=call.resolved_scope.scope_id,
                data=SelectionResolvedData(result=selection, resolved_scope=call.resolved_scope),
            )

            if selected_hits is None:
                # The rewriter may expand the query for retrieval only.
                retrieval_query = await self.rewrite_for_retrieval(
                    call, list(call.context.turns)
                )
                hits = await self._retriever.retrieve(
                    retrieval_query,
                    call.resolved_scope,
                    call.binding,
                    self._top_k,
                    access=call.request.access,
                    evidence_reader=self._evidence_reader,
                )
                evidence_question = retrieval_query
            else:
                hits = list(selected_hits)
            retrieved_chunk_ids = {hit.chunk_id for hit in hits}
            if len(retrieved_chunk_ids) != len(hits):
                raise ValueError("retrieval returned duplicate chunk IDs")
            search_context = call.request.model_copy(
                update={"session_id": None, "answer_id": None}
            )
            search_call = PinnedSearchCall(
                request=SearchRequest(
                    question=call.generation.question,
                    selection=call.request.effective_selection.selection,
                    inference=call.request.effective_inference.selection,
                ),
                context=search_context,
                resolved_scope=call.resolved_scope,
                binding=call.binding,
            )
            decision = await self._evidence_guard.check_retrieval(
                hits,
                # Sufficiency is judged on the effective search query; the
                # pinned original question still identifies the search call.
                evidence_question,
                support_binding,
                self._evidence_reader,
                search_call,
            )
            yield emit(
                RetrievalCompletedV2,
                binding_id=call.binding.binding_id,
                scope_id=call.resolved_scope.scope_id,
                data=RetrievalCompletedData(hit_count=len(hits)),
            )
            if not decision.sufficient:
                yield emit(
                    AnswerRefusedV2,
                    binding_id=call.binding.binding_id,
                    scope_id=call.resolved_scope.scope_id,
                    data=AnswerRefusedData(reason=decision.reason),
                )
                validate_answer_event_sequence_v2(events, require_terminal=True)
                return

            prompt = await self._context_builder.build_generation_prompt(
                call,
                call.generation.question,
                hits,
                generator_binding.budget_tokens or 4096,
            )
            generation = call.generation.model_copy(update={"prompt": prompt})
            grounded = GroundedGenerator(generator=self._generator)
            citations = {}
            answer_text: list[str] = []
            cited_ids: set[str] = set()
            async for draft in grounded.generate(generation, generator_binding):
                if not draft.citation_ids or not set(draft.citation_ids) <= retrieved_chunk_ids:
                    raise EvidenceInsufficient("citation_not_in_retrieved_evidence")
                checked = await self._evidence_guard.validate(
                    draft,
                    call.model_copy(update={"generation": generation}),
                    support_binding,
                    self._evidence_reader,
                )
                if not checked.supported:
                    if not answer_text:
                        yield emit(
                            AnswerRefusedV2,
                            binding_id=call.binding.binding_id,
                            scope_id=call.resolved_scope.scope_id,
                            data=AnswerRefusedData(reason=checked.reason),
                        )
                        validate_answer_event_sequence_v2(events, require_terminal=True)
                        return
                    raise EvidenceInsufficient(checked.reason)
                for citation in checked.verified_citations:
                    previous = citations.get(citation.citation_id)
                    if previous is not None and previous != citation:
                        raise ValueError("citation identity changed during one answer")
                    if previous is None:
                        citations[citation.citation_id] = citation
                        yield emit(
                            CitationReadyV2,
                            binding_id=call.binding.binding_id,
                            scope_id=call.resolved_scope.scope_id,
                            data=CitationReadyData(citation=citation),
                        )
                answer_text.append(draft.text)
                cited_ids.update(draft.citation_ids)
                yield emit(
                    AnswerDeltaV2,
                    binding_id=call.binding.binding_id,
                    scope_id=call.resolved_scope.scope_id,
                    data=AnswerDeltaData(
                        sentence_id=draft.sentence_id,
                        text=draft.text,
                        citation_ids=draft.citation_ids,
                    ),
                )

            if not answer_text:
                yield emit(
                    AnswerRefusedV2,
                    binding_id=call.binding.binding_id,
                    scope_id=call.resolved_scope.scope_id,
                    data=AnswerRefusedData(reason="no_verified_sentence"),
                )
                validate_answer_event_sequence_v2(events, require_terminal=True)
                return
            final = Answer(
                answer_id=call.context.answer_id,
                session_id=call.context.session_id,
                question=call.generation.question,
                status=AnswerTerminal.COMPLETED,
                text="".join(answer_text),
                requested_selection=call.request.effective_selection.selection,
                selection_result=selection,
                resolved_scope=call.resolved_scope,
                effective_selection=call.request.effective_selection,
                effective_inference=call.request.effective_inference,
                binding=call.binding,
                used_kb_ids=sorted({citation.kb_id for citation in citations.values()}),
                citations=[citations[citation_id] for citation_id in sorted(cited_ids)],
            )
            yield emit(
                AnswerCompletedV2,
                binding_id=call.binding.binding_id,
                scope_id=call.resolved_scope.scope_id,
                data=AnswerCompletedData(answer=final),
            )
            validate_answer_event_sequence_v2(events, require_terminal=True)
        except GeneratorExit:
            raise
        except asyncio.CancelledError:
            if events and events[-1].event not in {
                "answer.refused", "answer.failed", "answer.cancelled", "answer.completed"
            }:
                incomplete = any(event.event == "answer.delta" for event in events)
                yield emit(
                    AnswerCancelledV2,
                    binding_id=active_binding_id,
                    scope_id=active_scope_id,
                    data=AnswerCancelledData(reason="cancelled", incomplete=incomplete),
                )
                validate_answer_event_sequence_v2(events, require_terminal=True)
            raise
        except Exception as error:
            if events and events[-1].event in {
                "answer.refused", "answer.failed", "answer.cancelled", "answer.completed"
            }:
                raise
            if (
                isinstance(error, EvidenceInsufficient)
                and error.reason == "generator_format_invalid"
                and not any(event.event == "answer.delta" for event in events)
            ):
                # The model broke the answer/citation JSON contract before any
                # verified sentence was emitted. That is not usable evidence, so
                # refuse with a named category instead of a generic failure.
                yield emit(
                    AnswerRefusedV2,
                    binding_id=active_binding_id,
                    scope_id=active_scope_id,
                    data=AnswerRefusedData(reason="generator_format_invalid"),
                )
                validate_answer_event_sequence_v2(events, require_terminal=True)
                return
            incomplete = any(event.event == "answer.delta" for event in events)
            # The event's reason is a frozen, non-sensitive category; the
            # stable domain code belongs on ``Answer.error_code`` (A1 layer).
            reason = "answer_execution_failed"
            if active_binding_id is None:
                yield emit(
                    AnswerFailedV2,
                    binding_id=None,
                    scope_id=None,
                    data=AnswerFailedData(reason=reason, incomplete=incomplete),
                )
            else:
                yield emit(
                    AnswerFailedV2,
                    binding_id=active_binding_id,
                    scope_id=active_scope_id,
                    data=AnswerFailedData(reason=reason, incomplete=incomplete),
                )
            validate_answer_event_sequence_v2(events, require_terminal=True)
