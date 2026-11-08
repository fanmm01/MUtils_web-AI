from __future__ import annotations

import subprocess
import sys
from typing import get_type_hints

import pytest

from qa_assistant import QAService
from qa_contracts.answers import GenerationRequest, PinnedAnswerContext, PinnedRequestContext


def test_core_import_does_not_require_transport_or_runtime_packages() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import qa_assistant,sys; "
            "assert not {'fastapi','httpx','ollama'} & sys.modules.keys()",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_public_service_has_no_implicit_provider_side_effects() -> None:
    class NeverCall:
        def __getattr__(self, name: str) -> object:
            pytest.fail(f"provider method {name} was called")

    service = QAService(
        router=NeverCall(),
        retriever=NeverCall(),
        context_builder=NeverCall(),
        evidence_guard=NeverCall(),
        generator=NeverCall(),
    )

    from qa_contracts.models import InferenceBinding, InferencePolicy
    from qa_contracts.selection import PinnedKBTarget, ResolvedScope

    generation = GenerationRequest(
        generation_id="call1", answer_id="answer1", session_id="session1",
        scope_revision=1, inference_revision=1, binding_id="binding1",
        question="question", prompt="opaque prompt",
    )
    context = PinnedAnswerContext(
        session_id="session1", answer_id="answer1", scope_revision=1,
        inference_revision=1, principal_id="principal1",
        resolved_scope=ResolvedScope(scope_id="scope1", targets=[
            PinnedKBTarget(kb_id="kb1", version_id="v1")
        ]),
        effective_inference={"selection": {"policy": "local_only"}, "profile_revision": "profile1"},
        access={
            "principal_id": "principal1", "kb_ids": ["kb1"],
            "allowed_policies": ["local_only"],
        },
        current_segment_id="segment1",
    )
    request_context = PinnedRequestContext(
        session_id="session1", answer_id="answer1", principal_id="principal1",
        scope_revision=1, inference_revision=1,
        effective_selection={
            "selection": {
                "mode": "explicit", "targets": [{"kb_id": "kb1"}]
            },
            "source": "request",
        },
        effective_inference={"selection": {"policy": "local_only"}, "profile_revision": "profile1"},
        access=context.access,
    )
    binding = InferenceBinding(binding_id="binding1", policy=InferencePolicy.LOCAL_ONLY)
    events = [
        event
        async for event in service.answer(
            generation, context, request_context, context.resolved_scope, binding
        )
    ]
    assert events[0].event == "answer.accepted"
    assert events[-1].event == "answer.failed"
    assert events[-1].data.reason == "answer_execution_failed"
    assert events[-1].binding_id is None
    assert events[-1].scope_id is None


def test_contract_types_are_publicly_importable() -> None:
    from qa_assistant import ContextBuilder, EvidenceGuard, KnowledgeRouter
    from qa_contracts.answers import AnswerEvent, SearchRequest
    from qa_contracts.models import InferenceBinding
    from qa_contracts.ports import QAServicePort
    from qa_contracts.selection import RetrievalSelection

    assert AnswerEvent is not None
    assert SearchRequest is not None
    assert InferenceBinding is not None
    assert get_type_hints(QAService.__init__)
    assert RetrievalSelection is not None
    assert isinstance(
        QAService(
            router=KnowledgeRouter(
                catalog=object(), snapshots=object(), retriever=object(), reranker=object()
            ),
            retriever=object(),
            context_builder=ContextBuilder(token_counter=object()),
            evidence_guard=EvidenceGuard(snapshots=object(), support_checker=object()),
            generator=object(),
        ),
        QAServicePort,
    )
