"""C1: the rewriter may change the search query, never the pinned question."""

from __future__ import annotations

import pytest

from qa_assistant.context import ContextBuilder
from qa_assistant.service import QAService
from qa_contracts.answers import (
    DraftFragment,
    GenerationRequest,
    Hit,
    PinnedAnswerCall,
    PinnedAnswerContext,
    PinnedRequestContext,
)
from qa_contracts.models import (
    AccessScope,
    EffectiveInference,
    InferenceBinding,
    InferencePolicy,
    InferenceSelection,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_contracts.selection import (
    EffectiveSelection,
    PinnedKBTarget,
    ResolvedScope,
)

_DIGEST = "sha256:" + "e" * 64


def _role(role: ModelRole) -> RoleBinding:
    return RoleBinding(
        role=role,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=ModelIdentity(
            model_id=role.value,
            exact_tag=f"{role.value}:1",
            digest=_DIGEST,
            identity_status="resolved",
            runtime_target_id="local",
        ),
        runtime_target_id="local",
    )


class Rewriter:
    def __init__(self, rewritten: str) -> None:
        self.rewritten = rewritten
        self.calls = []

    async def stream(self, request, binding):
        self.calls.append(request.prompt)
        yield DraftFragment(text=self.rewritten)


class RecordingRetriever:
    def __init__(self) -> None:
        self.queries = []

    async def retrieve(self, query, scope, binding, k, **kwargs):
        self.queries.append(query)
        return [Hit(
            kb_id="kb", version_id="v1", revision_id="rev", chunk_id="chunk",
            content_hash="hash", text="pool configuration", score=1.0,
        )]


class Counter:
    async def count(self, request, binding):
        return 1


def _call(question: str = "连接池多大") -> PinnedAnswerCall:
    scope = ResolvedScope(
        scope_id="scope", targets=[PinnedKBTarget(kb_id="kb", version_id="v1")]
    )
    access = AccessScope(
        principal_id="p", kb_ids=["kb"], allowed_policies=[InferencePolicy.LOCAL_ONLY]
    )
    request = PinnedRequestContext(
        session_id="session",
        answer_id="answer",
        principal_id="p",
        scope_revision=1,
        inference_revision=1,
        effective_selection=EffectiveSelection(
            selection=__import__(
                "qa_contracts.selection", fromlist=["AutoSelection"]
            ).AutoSelection(),
            source="request",
        ),
        effective_inference=EffectiveInference(
            selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
            profile_revision="rev-1",
            source="request",
        ),
        access=access,
    )
    context = PinnedAnswerContext(
        session_id="session",
        answer_id="answer",
        scope_revision=1,
        inference_revision=1,
        principal_id="p",
        resolved_scope=scope,
        effective_inference=request.effective_inference,
        access=access,
        current_segment_id="segment",
    )
    binding = InferenceBinding(
        binding_id="binding",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[_role(ModelRole.REWRITER), _role(ModelRole.TOKEN_COUNTER)],
    )
    return PinnedAnswerCall(
        generation=GenerationRequest(
            generation_id="call",
            answer_id="answer",
            session_id="session",
            scope_revision=1,
            inference_revision=1,
            binding_id=binding.binding_id,
            question=question,
            prompt="opaque",
        ),
        context=context,
        request=request,
        resolved_scope=scope,
        binding=binding,
    )


@pytest.mark.asyncio
async def test_rewritten_query_is_used_for_retrieval_but_not_as_the_question() -> None:
    rewriter = Rewriter("数据库连接池 容量 配置")
    service = QAService(
        router=object(),
        retriever=RecordingRetriever(),
        context_builder=ContextBuilder(token_counter=Counter(), rewriter=rewriter),
        evidence_guard=object(),
        generator=object(),
    )
    call = _call("连接池多大")

    rewritten = await service.rewrite_for_retrieval(call, [])

    assert rewritten == "数据库连接池 容量 配置"
    assert call.generation.question == "连接池多大"
    assert rewriter.calls and "连接池多大" in rewriter.calls[0]


@pytest.mark.asyncio
async def test_no_rewriter_keeps_the_original_question_unchanged() -> None:
    service = QAService(
        router=object(),
        retriever=RecordingRetriever(),
        context_builder=ContextBuilder(token_counter=Counter()),
        evidence_guard=object(),
        generator=object(),
    )
    call = _call("连接池多大")

    assert await service.rewrite_for_retrieval(call, []) == "连接池多大"


@pytest.mark.asyncio
async def test_rewriter_that_returns_empty_is_rejected() -> None:
    service = QAService(
        router=object(),
        retriever=RecordingRetriever(),
        context_builder=ContextBuilder(
            token_counter=Counter(), rewriter=Rewriter("   ")
        ),
        evidence_guard=object(),
        generator=object(),
    )

    with pytest.raises(ValueError, match="empty query"):
        await service.rewrite_for_retrieval(_call(), [])
