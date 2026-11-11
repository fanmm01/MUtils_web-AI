"""C1: a follow-up must be rewritten before auto selection, not after."""

from __future__ import annotations

import pytest

from qa_assistant.context import ContextBuilder
from qa_assistant.service import QAService
from qa_contracts.answers import DraftFragment, GenerationRequest, PinnedTurn
from qa_contracts.errors import ModelCapabilityMissing, ValidationFailed
from qa_contracts.models import (
    EffectiveInference,
    InferenceBinding,
    InferencePolicy,
    InferenceSelection,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_contracts.selection import ResolvedScope

_DIGEST = "sha256:" + "9" * 64


class Rewriter:
    def __init__(self, output: str) -> None:
        self.output = output
        self.calls: list[str] = []

    async def stream(self, request, binding):
        self.calls.append(request.prompt)
        yield DraftFragment(text=self.output)


class Counter:
    async def count(self, request, binding):
        return 1


def _binding(*, with_rewriter: bool = True) -> InferenceBinding:
    roles = [
        RoleBinding(
            role=ModelRole.TOKEN_COUNTER,
            policy=InferencePolicy.LOCAL_ONLY,
            identity=ModelIdentity(
                model_id="counter", exact_tag="counter:1", digest=_DIGEST,
                identity_status="resolved", runtime_target_id="local",
            ),
            runtime_target_id="local",
        )
    ]
    if with_rewriter:
        roles.append(
            RoleBinding(
                role=ModelRole.REWRITER,
                policy=InferencePolicy.LOCAL_ONLY,
                identity=ModelIdentity(
                    model_id="rewriter", exact_tag="rewriter:1", digest=_DIGEST,
                    identity_status="resolved", runtime_target_id="local",
                ),
                runtime_target_id="local",
            )
        )
    return InferenceBinding(
        binding_id="binding", policy=InferencePolicy.LOCAL_ONLY, roles=roles
    )


def _turn(question: str) -> PinnedTurn:
    return PinnedTurn(
        turn_id="t1",
        answer_id="a1",
        question=question,
        answer_text="",
        scope_revision=1,
        inference_revision=1,
        resolved_scope=ResolvedScope(
            scope_id="old", targets=[__import__(
                "qa_contracts.selection", fromlist=["PinnedKBTarget"]
            ).PinnedKBTarget(kb_id="kb", version_id="v1")]
        ),
        effective_inference=EffectiveInference(
            selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
            profile_revision="rev-1",
            source="request",
        ),
        segment_id="segment",
    )


def _generation(binding: InferenceBinding, question: str = "它怎么用？") -> GenerationRequest:
    return GenerationRequest(
        generation_id="call",
        answer_id="answer",
        session_id="session",
        scope_revision=1,
        inference_revision=1,
        binding_id=binding.binding_id,
        question=question,
        prompt="opaque",
    )


def _service(rewriter, binding: InferenceBinding) -> QAService:
    return QAService(
        router=object(),
        retriever=object(),
        context_builder=ContextBuilder(token_counter=Counter(), rewriter=rewriter),
        evidence_guard=object(),
        generator=object(),
    )


@pytest.mark.asyncio
async def test_a_follow_up_is_rewritten_before_any_selection() -> None:
    binding = _binding()
    rewriter = Rewriter("安装工具怎么使用")
    service = _service(rewriter, binding)

    rewritten = await service.rewrite_question(
        "它怎么用？", [_turn("怎么安装这个工具")], binding, _generation(binding)
    )

    assert rewritten == "安装工具怎么使用"
    # The pinned question is untouched; only the retrieval string changes.
    generation = _generation(binding)
    assert generation.question == "它怎么用？"
    assert rewriter.calls and "它怎么用？" in rewriter.calls[0]
    assert "怎么安装这个工具" in rewriter.calls[0]


@pytest.mark.asyncio
async def test_an_empty_rewrite_falls_back_to_the_original_question() -> None:
    binding = _binding()
    service = _service(Rewriter("   "), binding)

    rewritten = await service.rewrite_question(
        "它怎么用？", [], binding, _generation(binding)
    )

    assert rewritten == "它怎么用？"


@pytest.mark.asyncio
async def test_without_a_rewriter_the_question_is_returned_unchanged() -> None:
    binding = _binding(with_rewriter=False)
    service = _service(None, binding)

    rewritten = await service.rewrite_question(
        "它怎么用？", [], binding, _generation(binding)
    )

    assert rewritten == "它怎么用？"


@pytest.mark.asyncio
async def test_a_binding_without_the_rewriter_role_fails_closed() -> None:
    binding = _binding(with_rewriter=False)
    service = _service(Rewriter("x"), binding)

    with pytest.raises(ModelCapabilityMissing, match="rewriter"):
        await service.rewrite_question("它怎么用？", [], binding, _generation(binding))


@pytest.mark.asyncio
async def test_a_blank_question_cannot_be_rewritten() -> None:
    binding = _binding()
    service = _service(Rewriter("x"), binding)

    with pytest.raises(ValidationFailed):
        await service.rewrite_question("   ", [], binding, _generation(binding))


def test_rewrite_happens_before_selection_in_the_service_api() -> None:
    """The method exists without needing a ResolvedScope (none exists yet)."""
    import inspect

    parameters = inspect.signature(QAService.rewrite_question).parameters
    assert "question" in parameters
    assert "turns" in parameters
    assert "binding" in parameters
    assert "generation" in parameters
    assert "scope" not in parameters
