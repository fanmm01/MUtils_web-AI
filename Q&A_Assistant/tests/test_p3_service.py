from __future__ import annotations

import pytest
from pydantic import ValidationError

from qa_assistant.service import QAService
from qa_contracts.answers import (
    GenerationRequest,
    Hit,
    PinnedAnswerContext,
    PinnedRequestContext,
    SearchRequest,
)
from qa_contracts.models import (
    EffectiveInference,
    InferenceBinding,
    InferencePolicy,
    InferenceSelection,
)
from qa_contracts.operations import AccessScope
from qa_contracts.selection import (
    EffectiveSelection,
    ExplicitSelection,
    KBTarget,
    PinnedKBTarget,
    ResolvedScope,
)


class Router:
    async def prepare(self, *args):
        return args

    async def select(self, *args):
        return args


class Retriever:
    def __init__(self):
        self.calls = []

    async def retrieve(
        self, query, scope, binding, k, *, access, resolved_scope=None, evidence_reader=None
    ):
        self.calls.append((query, scope, binding, k, access, resolved_scope, evidence_reader))
        return [
            Hit(
                kb_id=scope.targets[0].kb_id,
                version_id=scope.targets[0].version_id,
                revision_id="revision",
                content_hash="hash",
                chunk_id="chunk",
                text="pinned evidence",
                score=1.0,
            )
        ]


class Context:
    pass


class Guard:
    pass


class Generator:
    pass


def _service() -> tuple[QAService, Retriever]:
    retriever = Retriever()
    service = QAService(
        router=Router(),
        retriever=retriever,
        context_builder=Context(),
        evidence_guard=Guard(),
        generator=Generator(),
    )
    return service, retriever


def _pinned_call(*, allowed_kbs: list[str], resolved_kb: str = "kb-a", version: str = "v1"):
    selection = ExplicitSelection(targets=[KBTarget(kb_id="kb-a", version_id="v1")])
    inference = InferenceSelection(policy=InferencePolicy.LOCAL_ONLY)
    access = AccessScope(
        principal_id="principal",
        kb_ids=allowed_kbs,
        allowed_policies=[InferencePolicy.LOCAL_ONLY],
    )
    context = PinnedRequestContext(
        principal_id="principal",
        scope_revision=4,
        inference_revision=9,
        effective_selection=EffectiveSelection(selection=selection, source="request"),
        effective_inference=EffectiveInference(
            selection=inference, profile_revision="profile-revision", source="request"
        ),
        access=access,
    )
    request = SearchRequest(question="find evidence", selection=selection, inference=inference)
    scope = ResolvedScope(
        scope_id="scope",
        targets=[PinnedKBTarget(kb_id=resolved_kb, version_id=version)],
    )
    binding = InferenceBinding(binding_id="binding", policy=InferencePolicy.LOCAL_ONLY)
    return request, context, scope, binding


@pytest.mark.asyncio
async def test_search_uses_only_server_pinned_scope_and_access() -> None:
    service, retriever = _service()
    request, context, scope, binding = _pinned_call(allowed_kbs=["kb-a", "kb-b"])

    result = await service.search(request, context, scope, binding)

    assert len(retriever.calls) == 1
    query, used_scope, used_binding, top_k, access, used_resolved_scope, evidence_reader = (
        retriever.calls[0]
    )
    assert query == "find evidence"
    assert used_scope == scope
    assert used_binding == binding
    assert top_k == request.top_k
    assert access == context.access
    assert used_resolved_scope == scope
    assert evidence_reader is None
    assert result.resolved_scope == scope
    assert result.binding_id == binding.binding_id
    assert result.hits[0].revision_id == "revision"


@pytest.mark.asyncio
async def test_search_rejects_scope_outside_pinned_selection_before_retrieval() -> None:
    service, retriever = _service()
    request, context, scope, binding = _pinned_call(
        allowed_kbs=["kb-a", "kb-b"], resolved_kb="kb-b", version="v2"
    )

    with pytest.raises(ValueError, match="resolved scope differs"):
        await service.search(request, context, scope, binding)
    assert retriever.calls == []


@pytest.mark.asyncio
async def test_search_rejects_unauthorized_scope_before_retrieval() -> None:
    service, retriever = _service()
    request, context, scope, binding = _pinned_call(allowed_kbs=["kb-b"])

    with pytest.raises(ValueError, match="authorized KB set"):
        await service.search(request, context, scope, binding)
    assert retriever.calls == []


@pytest.mark.asyncio
async def test_answer_fails_closed_when_generation_lacks_current_user_question() -> None:
    service, retriever = _service()
    selection = ExplicitSelection(targets=[KBTarget(kb_id="kb-a", version_id="v1")])
    inference = InferenceSelection(policy=InferencePolicy.LOCAL_ONLY)
    access = AccessScope(
        principal_id="principal",
        kb_ids=["kb-a"],
        allowed_policies=[InferencePolicy.LOCAL_ONLY],
    )
    request_context = PinnedRequestContext(
        session_id="session",
        answer_id="answer",
        principal_id="principal",
        scope_revision=1,
        inference_revision=1,
        effective_selection=EffectiveSelection(selection=selection, source="request"),
        effective_inference=EffectiveInference(
            selection=inference, profile_revision="profile-r1", source="request"
        ),
        access=access,
    )
    scope = ResolvedScope(
        scope_id="scope",
        targets=[PinnedKBTarget(kb_id="kb-a", version_id="v1")],
    )
    pinned = PinnedAnswerContext(
        session_id="session",
        answer_id="answer",
        scope_revision=1,
        inference_revision=1,
        principal_id="principal",
        resolved_scope=scope,
        effective_inference=request_context.effective_inference,
        access=access,
        current_segment_id="segment",
    )
    generation = GenerationRequest(
        generation_id="generation",
        answer_id="answer",
        session_id="session",
        scope_revision=1,
        inference_revision=1,
        binding_id="binding",
        question="current user question",
        prompt="opaque prompt",
    )
    binding = InferenceBinding(binding_id="binding", policy=InferencePolicy.LOCAL_ONLY)

    with pytest.raises(ValidationError, match="question"):
        GenerationRequest.model_validate({
            "generation_id": "generation", "answer_id": "answer", "session_id": "session",
            "scope_revision": 1, "inference_revision": 1, "binding_id": "binding",
            "prompt": "opaque prompt",
        })
    events = [
        event
        async for event in service.answer(generation, pinned, request_context, scope, binding)
    ]
    assert events[-1].event == "answer.failed"
    assert events[-1].data.reason == "answer_execution_failed"
    assert retriever.calls == []
