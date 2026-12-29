"""Bounded, scope-aware conversation context preparation."""

from __future__ import annotations

import json

from qa_contracts.answers import PinnedAnswerCall, PinnedTurn, Turn
from qa_contracts.errors import FeatureNotImplemented
from qa_contracts.models import InferenceBinding, ModelRole
from qa_contracts.operations import AccessScope
from qa_contracts.selection import HistoryPolicy, ResolvedScope, RoutingContext

from .prompts import build_grounded_prompt, build_rewrite_prompt


class ContextBuilder:
    def __init__(self, *, token_counter: object, rewriter: object | None = None) -> None:
        self._token_counter = token_counter
        self._rewriter = rewriter

    async def bound(
        self,
        turns: list[PinnedTurn],
        budget: int,
        binding: InferenceBinding,
        call: PinnedAnswerCall,
    ) -> list[PinnedTurn]:
        if budget < 0:
            raise ValueError("context token budget must not be negative")
        if call.binding != binding:
            raise ValueError("history context must use the call's immutable binding")
        if not turns or budget == 0:
            return []
        if any(
            turn.terminal.value != "completed"
            or turn.segment_id != call.context.current_segment_id
            or turn.resolved_scope != call.resolved_scope
            or turn.scope_revision != call.request.scope_revision
            or turn.inference_revision != call.request.inference_revision
            for turn in turns
        ):
            raise ValueError("only completed turns from the pinned scope may enter generation")
        counter_binding = binding.require_role(ModelRole.TOKEN_COUNTER)
        selected: list[PinnedTurn] = []
        for turn in reversed(turns):
            candidate = [turn, *selected]
            request = call.generation.model_copy(
                update={
                    "prompt": json.dumps(
                        [item.model_dump(mode="json") for item in candidate],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                }
            )
            count = await self._token_counter.count(request, counter_binding)
            if count < 0:
                raise ValueError("token counter returned a negative count")
            if count > budget:
                break
            selected = candidate
        return selected

    def routing_context(
        self,
        question: str,
        turns: list[Turn],
        history_policy: HistoryPolicy,
        access: AccessScope,
    ) -> RoutingContext:
        if not question.strip() or not isinstance(access, AccessScope):
            raise ValueError("routing context requires a question and server-derived access")
        selected = [
            turn
            for turn in turns
            if isinstance(turn, PinnedTurn)
            and turn.terminal.value == "completed"
            and {target.kb_id for target in turn.resolved_scope.targets} <= set(access.kb_ids)
        ]
        if history_policy == HistoryPolicy.RESET_ON_SCOPE_CHANGE:
            return RoutingContext(user_questions=[], prior_kb_ids=[])
        questions = [turn.question for turn in selected[-8:] if turn.question.strip()]
        return RoutingContext(user_questions=questions, prior_kb_ids=[])

    def filter_for_scope(
        self, turns: list[Turn], scope: ResolvedScope, policy: HistoryPolicy
    ) -> list[Turn]:
        pinned = [turn for turn in turns if isinstance(turn, PinnedTurn)]
        if policy == HistoryPolicy.RESET_ON_SCOPE_CHANGE:
            return [
                turn
                for turn in pinned
                if turn.resolved_scope.targets == scope.targets
                and turn.terminal.value == "completed"
            ]
        # A carry policy may preserve authorized questions for intent only. The
        # legacy AnswerContext has no user-only segment field, so do not return
        # old turns that still contain their answer text or citation payload.
        return []

    async def rewrite(self, question: str, turns: list[Turn], binding: InferenceBinding) -> str:
        if self._rewriter is None:
            return question
        binding.require_role(ModelRole.REWRITER)
        raise FeatureNotImplemented("query rewrite requires a pinned generation request")

    async def rewrite_pinned(
        self,
        question: str,
        turns: list[PinnedTurn],
        binding: InferenceBinding,
        call: PinnedAnswerCall,
    ) -> str:
        if call.binding != binding:
            raise ValueError("rewrite context must use the call's immutable binding")
        if any(
            not isinstance(turn, PinnedTurn)
            or turn.terminal.value != "completed"
            or turn.segment_id != call.context.current_segment_id
            or turn.resolved_scope != call.resolved_scope
            or turn.scope_revision != call.request.scope_revision
            or turn.inference_revision != call.request.inference_revision
            for turn in turns
        ):
            raise ValueError("only completed turns from the pinned scope may enter query rewrite")
        if self._rewriter is None:
            return question
        role_binding = binding.require_role(ModelRole.REWRITER)
        prompt = build_rewrite_prompt(question, turns)
        request = call.generation.model_copy(update={"prompt": prompt})
        fragments = []
        async for fragment in self._rewriter.stream(request, role_binding):
            fragments.append(fragment.text)
        rewritten = "".join(fragments).strip()
        if not rewritten:
            raise ValueError("query rewriter returned an empty query")
        return rewritten

    async def build_generation_prompt(
        self,
        call: PinnedAnswerCall,
        question: str,
        evidence: list,
        token_budget: int,
        *,
        resolved_question: str | None = None,
    ) -> str:
        if not question.strip() or not evidence:
            raise ValueError("generation prompt requires a question and retrieved evidence")
        if question != call.generation.question:
            raise ValueError("generation prompt must use the pinned current user question")
        # The PinnedAnswerContext validator already proves every turn belongs to
        # this exact scope/revision; never pass old segments into the prompt.
        turns = list(call.context.turns)
        counter_binding = call.binding.require_role(ModelRole.TOKEN_COUNTER)
        selected: list[PinnedTurn] = []
        for turn in reversed(turns):
            candidate = [turn, *selected]
            prompt = build_grounded_prompt(
                call, question, candidate, evidence, resolved_question=resolved_question
            )
            counted = await self._token_counter.count(
                call.generation.model_copy(update={"prompt": prompt}), counter_binding
            )
            if counted < 0:
                raise ValueError("token counter returned a negative count")
            if counted > token_budget:
                break
            selected = candidate
        prompt = build_grounded_prompt(
            call, question, selected, evidence, resolved_question=resolved_question
        )
        counted = await self._token_counter.count(
            call.generation.model_copy(update={"prompt": prompt}), counter_binding
        )
        if counted < 0:
            raise ValueError("token counter returned a negative count")
        if counted > token_budget:
            raise ValueError("current question and evidence exceed the generation token budget")
        return prompt

    async def prompt_fits(self, call: PinnedAnswerCall, request, token_budget: int) -> bool:
        """Budget complete input plus reserved output, with a safety margin."""
        counter = call.binding.require_role(ModelRole.TOKEN_COUNTER)
        count = await self._token_counter.count(request, counter)
        if count < 0:
            raise ValueError("token counter returned a negative count")
        return count + request.max_tokens + max(128, token_budget // 20) <= token_budget
