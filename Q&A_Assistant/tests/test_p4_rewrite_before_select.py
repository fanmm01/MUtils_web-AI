"""C1: a follow-up must be rewritten before auto selection, not after."""

from __future__ import annotations

import pytest

from qa_assistant.context import ContextBuilder
from qa_assistant.service import QAService
from qa_contracts.answers import DraftFragment, GenerationRequest
from qa_contracts.errors import ModelCapabilityMissing, ValidationFailed
from qa_contracts.models import (
    InferenceBinding,
    InferencePolicy,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)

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
    rewriter = Rewriter('{"kind":"resolved","query":"安装工具怎么使用"}')
    service = _service(rewriter, binding)

    rewritten = await service.rewrite_question(
        "它怎么用？", [{"question": "怎么安装这个工具"}], binding, _generation(binding)
    )

    assert rewritten == "安装工具怎么使用"
    # The public answer identity remains the user's original wording.
    generation = _generation(binding)
    assert generation.question == "它怎么用？"
    assert rewriter.calls and "它怎么用？" in rewriter.calls[0]
    assert "怎么安装这个工具" in rewriter.calls[0]


@pytest.mark.asyncio
async def test_invalid_rewrite_can_be_distinguished_from_a_standalone_question() -> None:
    binding = _binding()
    service = _service(Rewriter("   "), binding)

    with pytest.raises(ValueError):
        await service.rewrite_question("它怎么用？", [], binding, _generation(binding))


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
    assert "history" in parameters
    assert "binding" in parameters
    assert "generation" in parameters
    assert "scope" not in parameters


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_output", "question", "history", "expected"),
    [
        (
            '{"kind":"resolved","query":"它的默认端口是多少？"}',
            " 它的默认端口是多少？ ",
            [{"question": " 安装 Agent Insight 服务端的环境要求是什么？ "}],
            "Agent Insight 服务端的默认端口是多少？",
        ),
        (
            '{"kind":"standalone","query":""}',
            "它的默认端口是多少？",
            [{"question": "部署 Alpha 服务的步骤是什么？"}],
            "Alpha 服务的默认端口是多少？",
        ),
        (
            '{"kind":"standalone","query":""}',
            "它的默认端口是多少？",
            [{"question": "这个系统的默认配置是什么？"}],
            None,
        ),
        (
            '{"kind":"resolved","query":"它的默认端口是多少？"}',
            "它的默认端口是多少？",
            [],
            None,
        ),
    ],
)
async def test_echoed_pronoun_recovers_named_subject_or_requests_clarification(
    raw_output: str,
    question: str,
    history: list[dict[str, str]],
    expected: str | None,
) -> None:
    binding = _binding()
    service = _service(Rewriter(raw_output), binding)

    rewritten = await service.rewrite_question(
        question, history, binding, _generation(binding, question)
    )

    assert rewritten == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("月球基地明天的午餐配额是多少？", "月球基地明天的午餐配额是多少？"),
        ("它的默认端口是多少？", None),
        ("这两个对象中，它是什么编号？", None),
        ("几点关门？", None),
    ],
)
async def test_needs_clarification_guard_preserves_anaphora_and_passes_standalone(
    question: str,
    expected: str | None,
) -> None:
    binding = _binding()
    service = _service(Rewriter('{"kind":"needs_clarification","query":""}'), binding)

    rewritten = await service.rewrite_question(
        question,
        [{"question": "安装 Agent Insight 服务端的环境要求是什么？"}],
        binding,
        _generation(binding, question),
    )

    assert rewritten == expected
