"""Provider-independent Q&A orchestration over frozen contracts."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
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
    AnswerPoint,
    AnswerRefusedData,
    AnswerRefusedV2,
    AnswerTerminal,
    CitationReadyData,
    CitationReadyV2,
    DraftSentence,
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
    SourceEvidence,
    ValidationIssue,
    validate_answer_event_sequence_v2,
)
from qa_contracts.errors import (
    EvidenceInsufficient,
    FeatureNotImplemented,
    TransientProviderError,
    ValidationFailed,
)
from qa_contracts.models import InferenceBinding, ModelRole
from qa_contracts.ports import EvidenceGuardPort, RevisionEvidenceReader
from qa_contracts.selection import (
    ExplicitSelection,
    PreparedSelection,
    ResolvedScope,
    RetrievalSelection,
    RoutingContext,
    SelectionResult,
    SelectionStatus,
)

from .answer_quality import (
    clearly_unresponsive,
    conflicting_sources,
    default_port_evidence,
    direct_evidence,
    faq_evidence,
    question_facets,
    source_answers,
)
from .calculation import resolve_calculation
from .calls import ModelCallRunner, OutputLimitExceeded
from .generation import (
    GroundedGenerator,
    ParseIssue,
    PointStreamBuffer,
    _unfence,
    parse_selection,
)
from .model_binding import InferenceBindingValidator
from .prompts import (
    FOLLOWUP_SCHEMA,
    build_followup_prompt,
    build_organized_prompt,
    build_repair_prompt,
    build_selection_prompt,
    points_schema,
    selection_schema,
)
from .selection_retrieval import SelectedRetrieval

_ANAPHORA = re.compile(
    r"它|他|她|其|该|此|这|那|前者|后者|刚才|上述|上面|前面|上一步|最开始|第一次|同上|同样"
)
_EXPLICIT_SUBJECT_QUESTION = re.compile(r"[\w\u4e00-\u9fff]{2,}的[\w\u4e00-\u9fff]{2,}")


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
        organized_answers: bool = False,
        answer_style: str = "strict_evidence",
        answer_max_points: int = 8,
        context_tokens: int = 8192,
        call_runner: ModelCallRunner | None = None,
        trace: object | None = None,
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
        self.organized_answers = organized_answers
        self._answer_style = answer_style
        self._answer_max_points = answer_max_points
        self._context_tokens = context_tokens
        self._trace = trace
        self._call_runner = call_runner or ModelCallRunner(generator, trace=trace)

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
        history: list[dict[str, str]],
        binding: InferenceBinding,
        generation: GenerationRequest,
    ) -> str | None:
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
        role_binding = self._binding_validator.require_role(binding, ModelRole.REWRITER)
        request = generation.model_copy(update={
            "prompt": build_followup_prompt(question, history),
            "stage": "rewrite",
            "response_schema": FOLLOWUP_SCHEMA,
            "max_tokens": 192,
            "temperature": 0.0,
            "context_tokens": min(
                self._context_tokens, role_binding.budget_tokens or self._context_tokens
            ),
        })
        async with asyncio.timeout(30):
            raw = await self._call_runner.collect(
                request, role_binding, stream=rewriter.stream
            )
        response = json.loads(_unfence(raw))
        if not isinstance(response, dict) or response.keys() != {"kind", "query"}:
            raise ValueError("rewriter returned an invalid response")
        kind, query = response["kind"], response["query"]
        # Some small models report success while echoing the unresolved pronoun.
        # Recover only the uniquely named subject of the most recent question.
        trimmed = question.strip()
        if re.match(r"^它的", trimmed) and (
            (kind == "resolved" and isinstance(query, str) and query.strip() == trimmed)
            or (kind == "standalone" and query == "")
        ):
            previous = (history[-1]["question"] if history else "").strip()
            named = re.fullmatch(
                r"(?:安装|部署|使用|启动|运行|配置)?\s*"
                r"([A-Za-z][\w.-]*(?: +[A-Z][A-Za-z0-9_.-]*)*"
                r"(?:\s*(?:服务端|客户端|平台|服务))?)\s*的"
                r"[^，,、和或与及；;？?]{1,40}[？?]?", previous,
                flags=re.ASCII,
            )
            return named[1].strip() + trimmed[1:] if named else None
        if kind == "standalone" and query == "":
            return question
        if kind == "needs_clarification" and query == "":
            if not _ANAPHORA.search(trimmed) and _EXPLICIT_SUBJECT_QUESTION.search(trimmed):
                return question
            return None
        if kind == "resolved" and isinstance(query, str):
            query = query.strip()
            if query and len(query) <= max(400, len(question) + 160) and "\n" not in query:
                return query
        raise ValueError("rewriter returned an invalid query")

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
        rewritten = await method(call.generation.question, turns, call.binding, call)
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
        # One explicit target is already selected. Use the pinned retrieval
        # path so a single-index ranking need not pass through a cross-KB merge.
        single_explicit = (
            isinstance(prepared.requested, ExplicitSelection)
            and len(prepared.pinned_targets) == 1
        )
        result, candidate_hits = await self._router.select_with_candidates(
            query,
            prepared,
            context,
            binding,
            full_retrieval_top_k=None if single_explicit else limit,
            retrieval_query=effective_query,
        )
        if result.status != SelectionStatus.RESOLVED:
            return result, None
        if candidate_hits is not None:
            # Each KB was retrieved once; merging is the federated retriever's
            # job so scores are one comparable text metric and the global top_k
            # is honoured. Concatenating per-KB lists would leak KB order and
            # return up to ``len(targets) * top_k`` hits.
            per_kb = {target.kb_id: list(candidate_hits[target.kb_id]) for target in result.targets}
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
            hits = list(selected.hits[: request.top_k])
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

    async def _organized_answer_call(
        self,
        call: PinnedAnswerCall,
        *,
        selected_hits: tuple[Hit, ...] | None,
        retrieval_question: str | None,
    ) -> AsyncIterator[AnswerEventV2]:
        """Select sources, organize, and repair failed targets once per stage.

        Only verified points become deltas. Provider interruptions remain execution
        failures, not extra generation attempts. State belongs to this invocation.
        """
        events: list[AnswerEventV2] = []
        sources: list[SourceEvidence] = []
        accepted: list[AnswerPoint] = []
        citations: dict = {}
        binding_id = None
        scope_id = None
        selection = SelectionResult(
            status=SelectionStatus.RESOLVED,
            mode=call.request.effective_selection.selection.mode,
            targets=call.resolved_scope.targets,
            reason="authorized candidate scope pinned before evidence selection",
            policy_version=call.resolved_scope.policy_version,
        )

        def emit(kind, data):
            event = kind(
                answer_id=call.generation.answer_id,
                session_id=call.generation.session_id,
                seq=len(events) + 1,
                scope_revision=call.request.scope_revision,
                inference_revision=call.request.inference_revision,
                binding_id=binding_id,
                scope_id=scope_id,
                data=data,
            )
            events.append(event)
            return event

        def snapshot(status=AnswerTerminal.COMPLETED, **updates):
            values = dict(
                answer_id=call.generation.answer_id,
                session_id=call.generation.session_id,
                question=call.generation.question,
                status=status,
                text="".join(point.text for point in accepted),
                requested_selection=call.request.effective_selection.selection,
                selection_result=selection,
                resolved_scope=call.resolved_scope,
                effective_selection=call.request.effective_selection,
                effective_inference=call.request.effective_inference,
                binding=call.binding,
                used_kb_ids=sorted({source.citation.kb_id for source in sources}),
                citations=list(citations.values()),
                answer_points=list(accepted),
                source_evidence=list(sources),
                trace_id=call.generation.answer_id,
            )
            values.update(updates)
            return Answer(**values)

        async def record(stage, **kwargs):
            await self._call_runner.record(call.generation.answer_id, stage, **kwargs)

        def request_for(stage, prompt, schema, attempt=0, max_tokens=1024):
            context_tokens = min(
                self._context_tokens,
                call.binding.require_role(ModelRole.GENERATOR).budget_tokens
                or self._context_tokens,
            )
            return call.generation.model_copy(
                update={
                    "generation_id": f"generation_{uuid.uuid4().hex}",
                    "stage": stage,
                    "attempt": attempt,
                    "prompt": prompt,
                    "response_schema": schema,
                    "temperature": 0.0,
                    "max_tokens": min(max_tokens, max(64, context_tokens // 4)),
                    "context_tokens": context_tokens,
                }
            )

        async def fits(request):
            return await self._context_builder.prompt_fits(
                call, request, request.context_tokens or self._context_tokens
            )

        async def collect(request, role_binding):
            raw = []
            try:
                async for fragment in self._call_runner.stream(
                    request, role_binding, buffered=True
                ):
                    raw.append(fragment.text)
            except OutputLimitExceeded:
                return "".join(raw), True
            return "".join(raw), False

        def repeat_of_accepted(text, *, similar=False):
            # A repair may only fill failed targets. Suppress repeated sentences,
            # including small rewrites, rather than appending a second copy.
            from difflib import SequenceMatcher

            def normalize(value):
                return re.sub(r"[\W_]+", "", value.casefold())

            normalized = normalize(text)
            return any(
                normalized == normalize(point.text)
                or (
                    similar
                    and SequenceMatcher(None, normalized, normalize(point.text)).ratio() > 0.86
                )
                for point in accepted
            )

        try:
            yield emit(AnswerAcceptedV2, {})
            self._binding_validator.validate(call.binding)
            if self._evidence_reader is None:
                raise FeatureNotImplemented("authorized revision evidence reader")
            support_binding = call.binding.require_role(ModelRole.SUPPORT_CHECKER)
            generator_binding = call.binding.require_role(ModelRole.GENERATOR)
            binding_id = call.binding.binding_id
            yield emit(InferenceBoundV2, InferenceBoundData(binding=call.binding))
            scope_id = call.resolved_scope.scope_id
            yield emit(
                SelectionResolvedV2,
                SelectionResolvedData(result=selection, resolved_scope=call.resolved_scope),
            )
            if selected_hits is None:
                hits = await self._retriever.retrieve(
                    retrieval_question or call.generation.question,
                    call.resolved_scope,
                    call.binding,
                    self._top_k,
                    access=call.request.access,
                    evidence_reader=self._evidence_reader,
                )
            else:
                hits = list(selected_hits)
            if not hasattr(self._evidence_guard, "prepare_sources"):
                raise FeatureNotImplemented("organized evidence preparation")
            quarantined: list[dict[str, str]] = []
            sources = await self._evidence_guard.prepare_sources(
                hits,
                call,
                self._evidence_reader,
                on_quarantined=lambda hit, reason: quarantined.append(
                    {
                        "chunk_id": hit.chunk_id,
                        "reason_code": reason,
                    }
                ),
                candidate_limit=self._top_k,
            )
            await record(
                "retrieval.candidates",
                details={
                    "hit_count": len(hits),
                    "safe_count": len(sources),
                    "quarantined_count": len(hits) - len(sources),
                },
                payload={
                    "question": call.generation.question,
                    "sources": [source.model_dump(mode="json") for source in sources],
                    "retrieved_hits": [hit.model_dump(mode="json") for hit in hits],
                    "quarantined": quarantined,
                },
            )
            question = retrieval_question or call.generation.question
            calculation_type, calculation = (
                resolve_calculation(question, sources) if sources else ("", None)
            )
            facets = [question] if calculation_type else question_facets(question)

            def answers_a_facet(text, source):
                return any(source_answers(facet, text, source) for facet in facets)

            def answers_no_facet(text):
                return all(clearly_unresponsive(facet, text) for facet in facets)

            refusal = (
                "no_evidence" if not sources
                else "unsupported_calculation" if calculation_type == "unsupported"
                else "conflicting_evidence" if (
                    (calculation is not None and calculation.conflict)
                    or (calculation is None and conflicting_sources(question, sources))
                )
                else None
            )
            if refusal:
                sources = []
                yield emit(RetrievalCompletedV2, RetrievalCompletedData(hit_count=0))
                await record(
                    "terminal", outcome="refused", reason_code=refusal,
                )
                yield emit(AnswerRefusedV2, AnswerRefusedData(reason=refusal))
                validate_answer_event_sequence_v2(events, require_terminal=True)
                return

            # Keep full originals in the result, but bound model context explicitly.
            # When a deterministic calculation succeeded on the full source set,
            # skip selector-budget truncation so no contributing or cited chunk is lost.
            candidates = list(sources)
            if calculation is None:
                while candidates:
                    selector_request = request_for(
                        "selection",
                        build_selection_prompt(question, candidates),
                        selection_schema([source.ref for source in candidates]),
                        max_tokens=256,
                    )
                    if await fits(selector_request):
                        break
                    removed = candidates.pop()
                    sources = [
                        source.model_copy(update={"selection_reason": "context_budget_excluded"})
                        if source.ref == removed.ref
                        else source
                        for source in sources
                    ]
            chosen: list[int] = []
            proven_quotes: dict[int, list[str]] = {}
            selection_issues: list[ValidationIssue] = []
            excerpt = (
                None if calculation_type
                else faq_evidence(question, sources) or default_port_evidence(question, sources)
            )
            excerpt_check = None
            if excerpt is not None:
                excerpt_check = await self._evidence_guard.validate_organized(
                    DraftSentence(sentence_id="verbatim", text=excerpt.text,
                                  citation_ids=[excerpt.source.citation.chunk_id]),
                    call, support_binding, self._evidence_reader,
                )
                if not excerpt_check.supported:
                    excerpt = None
            direct = excerpt or (
                None if calculation_type else direct_evidence(question, candidates)
            )
            if excerpt is not None:
                candidates = [excerpt.source]
                chosen = [excerpt.source.ref]
            elif not candidates:
                await record(
                    "prompt.budget", outcome="limited", message="问题与单条资料超过上下文预算。"
                )
            elif not calculation_type:
                for attempt in range(2):
                    selector_request = request_for(
                        "selection" if attempt == 0 else "selection_repair",
                        build_selection_prompt(
                            question, candidates, selection_issues or None
                        ),
                        selection_schema([source.ref for source in candidates]),
                        attempt=attempt,
                        max_tokens=256,
                    )
                    if not await fits(selector_request):
                        await record(
                            "repair.exhausted",
                            outcome="limited",
                            message="选择纠错提示词超出预算，不增加额外调用。",
                        )
                        break
                    try:
                        raw, limited = await collect(selector_request, generator_binding)
                    except TransientProviderError:
                        if direct is None and calculation is None:
                            raise
                        chosen, proven_quotes, selection_issues = [], {}, []
                        await record(
                            "evidence.selection", outcome="fallback",
                            details={"reason_code": "provider_unavailable"},
                        )
                        break
                    chosen, proposed, selection_issues = parse_selection(
                        raw, {source.ref for source in candidates}
                    )
                    by_ref = {source.ref: source for source in candidates}
                    proven_quotes = {}
                    for item in proposed:
                        source = by_ref[item.ref]
                        if (
                            item.target.strip() not in question
                            or item.quote.strip() not in source.citation.quote
                        ):
                            selection_issues.append(ValidationIssue(
                                reason_code="selector_evidence_not_verbatim", field_path="evidence",
                                message="问题目标和证据引文必须逐字来自问题及对应编号的资料。",
                            ))
                        elif answers_a_facet(item.quote, source) or calculation_type:
                            proven_quotes.setdefault(item.ref, []).append(item.quote.strip())
                    if limited and not selection_issues:
                        selection_issues = [
                            ValidationIssue(
                                reason_code="output_truncated", message="选择输出超过本轮长度限制。"
                            )
                        ]
                    await record(
                        "evidence.selection",
                        attempt=attempt,
                        outcome="invalid" if selection_issues else "ok",
                        payload={
                            "selected": chosen,
                            "issues": [issue.model_dump(mode="json") for issue in selection_issues],
                        },
                    )
                    if not selection_issues:
                        break
                if selection_issues:
                    chosen = [source.ref for source in candidates[:3]]
                    await record(
                        "repair.exhausted",
                        outcome="fallback",
                        message="选择纠错后仍不合格，采用有界候选继续校验。",
                    )
            relevant = [
                source for source in candidates
                if source.ref in proven_quotes
                or answers_a_facet(source.citation.quote, source)
            ]
            if calculation_type and calculation is None:
                relevant = []
            relevant_ids = {source.ref for source in relevant}
            if direct is not None:
                relevant_ids.add(direct.source.ref)
            if calculation is not None:
                relevant_ids.update(source.ref for source in calculation.sources)
            chosen_set = set(chosen) & relevant_ids
            if direct is not None and chosen:
                chosen_set.add(direct.source.ref)
            if calculation is not None:
                chosen_set.update(source.ref for source in calculation.sources)
            budget_limited = len(candidates) < len(sources)
            selection_reason = "selector_fallback" if selection_issues else "selected_by_model"
            if excerpt is not None:
                selection_reason = "verbatim_answer"
            if calculation is not None:
                selection_reason = "verified_arithmetic"
            sources = [
                source.model_copy(
                    update={
                        "selected": source.ref in chosen_set,
                        "selection_reason": selection_reason
                        if source.ref in chosen_set
                        else source.selection_reason,
                    }
                )
                for source in candidates if source.ref in relevant_ids
            ]
            if not sources:
                yield emit(RetrievalCompletedV2, RetrievalCompletedData(hit_count=0))
                reason = "insufficient_calculation_evidence" if calculation_type else "no_evidence"
                await record("terminal", outcome="refused", reason_code=reason)
                yield emit(AnswerRefusedV2, AnswerRefusedData(reason=reason))
                validate_answer_event_sequence_v2(events, require_terminal=True)
                return
            yield emit(
                RetrievalCompletedV2,
                RetrievalCompletedData(hit_count=len(sources), source_evidence=sources),
            )
            selected = [source for source in sources if source.selected]
            pending: dict[str, list[ValidationIssue]] = {}
            seen_targets: set[str] = set()
            issue_counter = 0

            async def check_row(row, target):
                """Return a checked point/citations or diagnostic facts only."""
                nonlocal issue_counter
                if isinstance(row, ParseIssue):
                    issues = [row]
                    checked = None
                else:
                    by_ref = {str(source.ref): source for source in selected}
                    unknown = [ref for ref in row.citation_ids if ref not in by_ref]
                    if unknown:
                        issues = [
                            ValidationIssue(
                                reason_code="citation_not_in_selected_evidence",
                                field_path="citation_ids",
                                offending_text=row.text,
                                actual=",".join(unknown),
                                required=",".join(by_ref),
                                message="引用编号不属于本轮选中资料；只能使用允许的编号重新引用。",
                            )
                        ]
                        checked = None
                    else:
                        mapped = row.model_copy(
                            update={
                                "sentence_id": target,
                                "citation_ids": [
                                    by_ref[ref].citation.chunk_id for ref in row.citation_ids
                                ],
                            }
                        )
                        checked = await self._evidence_guard.validate_organized(
                            mapped, call, support_binding, self._evidence_reader,
                            question=(
                                question if not any(
                                    answers_a_facet(row.text, by_ref[ref])
                                    for ref in row.citation_ids
                                ) and not answers_no_facet(row.text)
                                else None
                            ),
                        )
                        issues = list(checked.issues)
                        if checked.supported and answers_no_facet(row.text):
                            issues.append(ValidationIssue(
                                reason_code="claim_does_not_answer_question", field_path="text",
                                message="该要点没有直接回答当前问题所问的属性或条件。",
                                offending_text=row.text, evidence_refs=mapped.citation_ids,
                            ))
                        if not checked.supported and not issues:
                            issues = [
                                ValidationIssue(
                                    reason_code=checked.reason or "claim_not_supported",
                                    message="所引资料不能支持该断言，请据同一资料改写或明确放弃。",
                                    offending_text=row.text,
                                    evidence_refs=mapped.citation_ids,
                                )
                            ]
                        if checked.supported and not issues:
                            # Only verified text enters the answer stream.
                            return (
                                AnswerPoint(
                                    point_id=target,
                                    text=row.text + "\n",
                                    citation_ids=mapped.citation_ids,
                                ),
                                checked.verified_citations,
                                [],
                            )
                fixed = []
                reverse = {source.citation.chunk_id: str(source.ref) for source in selected}
                for issue in issues[:8]:
                    issue_counter += 1
                    fixed.append(
                        ValidationIssue(
                            **{
                                **issue.model_dump(),
                                "issue_id": f"issue-{issue_counter}",
                                "point_id": target,
                                "offending_text": issue.offending_text[:600],
                                "evidence_quote": issue.evidence_quote[:1200],
                                "evidence_refs": [
                                    reverse.get(ref, ref) for ref in issue.evidence_refs
                                ],
                            }
                        )
                    )
                return None, [], fixed

            def point_events(point, checked_citations):
                new_citations = []
                for citation in checked_citations:
                    previous = citations.get(citation.citation_id)
                    if previous is not None and previous != citation:
                        raise ValueError("citation identity changed during one answer")
                    if previous is None:
                        new_citations.append(citation)
                        yield emit(CitationReadyV2, CitationReadyData(citation=citation))
                # Promote the point and citations together immediately before its
                # delta; cancellation after citation.ready cannot create a snapshot
                # containing a point/text that was never sent.
                for citation in new_citations:
                    citations[citation.citation_id] = citation
                accepted.append(point)
                yield emit(
                    AnswerDeltaV2,
                    AnswerDeltaData(
                        sentence_id=point.point_id,
                        point_id=point.point_id,
                        text=point.text,
                        citation_ids=point.citation_ids,
                    ),
                )

            async def streamed_rows(request, *, repair=False, abandoned=None):
                buffer = PointStreamBuffer(
                    repair=repair, max_points=self._answer_max_points + int(repair)
                )
                limited = False
                buffered_rows: list[DraftSentence | ParseIssue] = []
                try:
                    async for fragment in self._call_runner.stream(request, generator_binding):
                        for row in buffer.feed(fragment):
                            if repair:
                                buffered_rows.append(row)
                            else:
                                yield row
                except OutputLimitExceeded:
                    limited = True
                tail, dropped = buffer.finish()
                if abandoned is not None:
                    abandoned.extend(dropped)
                for row in buffered_rows:
                    yield row
                for row in tail:
                    yield row
                if limited and not tail:
                    yield ParseIssue(
                        reason_code="output_truncated",
                        field_path="output",
                        message="模型输出达到长度限制，请修正剩余目标或明确放弃。",
                    )

            if calculation is not None:
                ready = [source.citation for source in calculation.sources]
                point = AnswerPoint(
                    point_id="p1", text=calculation.text + "\n",
                    citation_ids=[citation.chunk_id for citation in ready],
                )
                await record("claim.validation", outcome="ok", reason_code="verified_arithmetic")
                for event in point_events(point, ready):
                    yield event
            elif selected and excerpt is None:
                generation_request = request_for(
                    "organization",
                    build_organized_prompt(
                        call, selected, max_points=self._answer_max_points,
                        resolved_question=retrieval_question, style=self._answer_style,
                    ),
                    points_schema([str(source.ref) for source in selected]),
                )
                if await fits(generation_request):
                    position = 0
                    async for row in streamed_rows(generation_request):
                        if (
                            isinstance(row, ParseIssue)
                            and row.reason_code == "point_limit_exceeded"
                        ):
                            continue
                        position += 1
                        target = f"p{position}"
                        point, ready, issues = await check_row(row, target)
                        if point is not None:
                            if (
                                len(accepted) < self._answer_max_points
                                and not repeat_of_accepted(point.text)
                            ):
                                for event in point_events(point, ready):
                                    yield event
                        elif len(accepted) < self._answer_max_points:
                            pending[target] = issues
                    await record(
                        "claim.validation",
                        outcome="needs_repair" if pending else "ok",
                        details={"accepted_count": len(accepted), "pending_count": len(pending)},
                        payload={
                            "issues": [
                                issue.model_dump(mode="json")
                                for issues in pending.values()
                                for issue in issues
                            ]
                        },
                    )
                else:
                    budget_limited = True
                    await record(
                        "prompt.budget",
                        outcome="limited",
                        message="选中资料与整理提示词超过预算，保留原文。",
                    )
            if pending and len(accepted) < self._answer_max_points:
                # All first-pass failures share ONE repair, including formatting.
                repair_issues = [issue for issues in pending.values() for issue in issues][:64]
                repair_request = request_for(
                    "organization_repair",
                    build_repair_prompt(
                        call,
                        selected,
                        repair_issues,
                        [
                            {
                                **point.model_dump(mode="json"),
                                "citation_ids": [
                                    str(source.ref)
                                    for source in selected
                                    if source.citation.chunk_id in point.citation_ids
                                ],
                            }
                            for point in accepted
                        ],
                        resolved_question=retrieval_question, style=self._answer_style,
                    ),
                    points_schema([str(source.ref) for source in selected], repair=True),
                    attempt=1,
                )
                if await fits(repair_request):
                    await record(
                        "repair.requested",
                        attempt=1,
                        message="已汇总失败要点及具体诊断，统一修正一次。",
                        details={"target_count": len(pending)},
                    )
                    abandoned: list[str] = []
                    async for row in streamed_rows(
                        repair_request, repair=True, abandoned=abandoned
                    ):
                        if (
                            isinstance(row, ParseIssue)
                            and row.reason_code == "point_limit_exceeded"
                        ):
                            continue
                        target = row.point_id if isinstance(row, ParseIssue) else row.sentence_id
                        if target not in pending or target in seen_targets or target in abandoned:
                            await record(
                                "repair.validated",
                                outcome="rejected",
                                message="修正返回未知、已完成或重复目标，不追加输出。",
                            )
                            continue
                        seen_targets.add(target)
                        point, ready, issues = await check_row(row, target)
                        if (
                            point is not None
                            and len(accepted) < self._answer_max_points
                            and not repeat_of_accepted(point.text, similar=True)
                        ):
                            for event in point_events(point, ready):
                                yield event
                            del pending[target]
                            await record(
                                "repair.validated",
                                attempt=1,
                                outcome="ok",
                                message="失败目标修正后通过完整校验。",
                            )
                        else:
                            await record(
                                "repair.validated",
                                attempt=1,
                                outcome="invalid",
                                message="修正后仍不受支持或重复已通过内容，不再重试。",
                                payload={
                                    "issues": [issue.model_dump(mode="json") for issue in issues]
                                },
                            )
                    if pending:
                        await record(
                            "repair.exhausted",
                            outcome="invalid",
                            message="本轮纠错后仍有未通过或已放弃目标，不增加第三次调用。",
                        )
                else:
                    await record(
                        "repair.exhausted",
                        outcome="limited",
                        message="纠错提示词超过预算，保留有效结果，不拆成多次调用。",
                    )
            if not accepted and direct is not None:
                source = direct.source
                exact = DraftSentence(
                    sentence_id="verbatim", text=direct.text,
                    citation_ids=[source.citation.chunk_id],
                )
                verified = excerpt_check if excerpt is not None else None
                if verified is None:
                    checker = getattr(self._evidence_guard, "_support_checker", None)
                    has_live_judge = (
                        checker is not None
                        and callable(getattr(checker, "check_organized", None))
                        and (
                            getattr(checker, "call_runner", None) is not None
                            or getattr(checker, "_runtime", None) is not None
                        )
                    )
                    verified = await self._evidence_guard.validate_organized(
                        exact, call, support_binding, self._evidence_reader,
                        question=question if (not chosen and has_live_judge) else None,
                    )
                if verified.supported:
                    # Restore this source's selected flag for the same immutable citation.
                    sources = [
                        item.model_copy(
                            update={"selected": True, "selection_reason": "verbatim_answer"}
                        ) if item.ref == source.ref else item
                        for item in sources
                    ]
                    point = AnswerPoint(
                        point_id="verbatim", text=direct.text + "\n",
                        citation_ids=exact.citation_ids,
                    )
                    await record("claim.validation", outcome="ok", reason_code="verified_verbatim")
                    for event in point_events(point, verified.verified_citations):
                        yield event
                    pending.clear()
                    budget_limited = False
            missing_facets = [
                facet for facet in facets
                if len(facets) > 1 and accepted
                and not any(
                    source_answers(facet, point.text, source)
                    for point in accepted
                    for source in sources
                    if source.citation.chunk_id in point.citation_ids
                )
            ]
            mode = (
                "organized"
                if accepted and not pending and not budget_limited and not missing_facets
                else ("partial" if accepted else "source_only")
            )
            note = {
                "organized": "已根据选中原文整理，每个要点均通过本轮支持检查。",
                "partial": "仅保留已验证要点；部分输出经一次纠错仍未通过，或上下文受限。",
                "source_only": "已找到可信来源；本轮未形成通过校验的AI整理，以下仅供原文参考。",
            }[mode]
            if not chosen and not accepted:
                note = "模型未采纳候选资料；以下为检索原文，不作为已回答问题的证明。"
            if missing_facets:
                note = "以下问题缺少足够依据：" + "、".join(missing_facets)
            final = snapshot(
                answer_mode=mode, coverage_note=note, unanswered_facets=missing_facets
            )
            await record(
                "terminal",
                outcome=mode,
                message=note,
                details={"accepted_count": len(accepted), "unresolved_count": len(pending)},
            )
            yield emit(AnswerCompletedV2, AnswerCompletedData(answer=final))
            validate_answer_event_sequence_v2(events, require_terminal=True)
        except asyncio.CancelledError:
            if events and events[-1].event not in {
                "answer.completed",
                "answer.failed",
                "answer.refused",
                "answer.cancelled",
            }:
                final = snapshot(
                    AnswerTerminal.CANCELLED,
                    incomplete=bool(accepted),
                    coverage_note="执行已取消，保留此前通过校验的内容。",
                )
                yield emit(
                    AnswerCancelledV2,
                    AnswerCancelledData(
                        reason="cancelled", incomplete=bool(accepted), answer=final
                    ),
                )
            raise
        except Exception as error:
            if events and events[-1].event in {
                "answer.completed",
                "answer.failed",
                "answer.refused",
                "answer.cancelled",
            }:
                raise
            code = getattr(getattr(error, "code", None), "value", "answer_execution_failed")
            await record(
                "terminal",
                outcome="failed",
                message="问答执行异常，未进入额外模型纠错。",
                details={"reason_code": code, "exception_class": type(error).__name__},
            )
            if not any(event.event == "retrieval.completed" for event in events):
                sources = []
            final = snapshot(
                AnswerTerminal.FAILED,
                error_code=code,
                incomplete=bool(accepted),
                coverage_note="仅保留中断前已核验的要点和引用。" if accepted else "",
            )
            yield emit(
                AnswerFailedV2,
                AnswerFailedData(reason=code, incomplete=bool(accepted), answer=final),
            )
        finally:
            clear = getattr(self._call_runner, "clear", None)
            if callable(clear):
                clear(call.generation.answer_id)

    async def _answer_call(
        self,
        call: PinnedAnswerCall,
        *,
        selected_hits: tuple[Hit, ...] | None = None,
        retrieval_question: str | None = None,
    ) -> AsyncIterator[AnswerEvent | AnswerEventV2]:
        """One grounded answer. ``retrieval_question`` may be a rewritten query.

        The pinned question remains the public answer and event identity. A
        conversation rewrite supplies a resolved question for retrieval and
        grounding against the current evidence.
        """
        if self.organized_answers:
            async for event in self._organized_answer_call(
                call, selected_hits=selected_hits, retrieval_question=retrieval_question
            ):
                yield event
            return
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
                retrieval_query = await self.rewrite_for_retrieval(call, list(call.context.turns))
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
            search_context = call.request.model_copy(update={"session_id": None, "answer_id": None})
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
                resolved_question=(
                    evidence_question if evidence_question != call.generation.question else None
                ),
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
                "answer.refused",
                "answer.failed",
                "answer.cancelled",
                "answer.completed",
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
                "answer.refused",
                "answer.failed",
                "answer.cancelled",
                "answer.completed",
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
