"""C1: evidence sufficiency may use the rewritten query, never a new question."""

from __future__ import annotations

import hashlib

import pytest

from qa_assistant.context import ContextBuilder
from qa_assistant.evidence import EvidenceGuard
from qa_assistant.selection_retrieval import SelectedRetrieval
from qa_assistant.service import QAService
from qa_contracts.answers import (
    AnswerTerminal,
    CitationMetadata,
    DraftFragment,
    GenerationRequest,
    Hit,
    PinnedAnswerContext,
    PinnedRequestContext,
)
from qa_contracts.knowledge import Chunk, Locator, LocatorKind, Revision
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
    AutoSelection,
    EffectiveSelection,
    PinnedKBTarget,
    ResolvedScope,
)

_DIGEST = "sha256:" + "f" * 64
_CHUNK_TEXT = "数据库连接池容量上限的配置步骤如下"
_CONTENT_HASH = hashlib.sha256(_CHUNK_TEXT.encode()).hexdigest()
_LOCATOR = Locator(kind=LocatorKind.TEXT_LINES, start_line=1, end_line=1)


class Reader:
    def __init__(self) -> None:
        self.chunk = Chunk(
            chunk_id="chunk",
            kb_id="kb",
            version_id="v1",
            revision_id="revision",
            content_hash=_CONTENT_HASH,
            text=_CHUNK_TEXT,
            locator=_LOCATOR,
            ordinal=0,
        )

    async def load_chunks(self, chunk_ids, scope, access):
        return [self.chunk] if self.chunk.chunk_id in chunk_ids else []

    async def load_revision(self, revision_id, scope, access):
        return Revision(
            revision_id=revision_id, document_id="doc", normalized_text=_CHUNK_TEXT
        )

    async def load_citation_metadata(self, revision_id, scope, access):
        revision = await self.load_revision(revision_id, scope, access)
        return CitationMetadata(
            revision_id=revision_id,
            revision_digest=revision.digest(),
            kb_name="KB",
            document_title="Doc",
        )


class Checker:
    async def check(self, sentence, chunks, binding):
        return True


class Generator:
    async def stream(self, request, binding):
        yield DraftFragment(text='{"text": "按步骤配置。", "citation_ids": ["chunk"]}\n')


class Counter:
    async def count(self, request, binding):
        return 1


class Retriever:
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def retrieve(self, query, scope, binding, k, **kwargs):
        self.queries.append(query)
        return [_hit()]


def _hit() -> Hit:
    return Hit(
        kb_id="kb",
        version_id="v1",
        revision_id="revision",
        chunk_id="chunk",
        content_hash=_CONTENT_HASH,
        text=_CHUNK_TEXT,
        score=1.0,
        locator=_LOCATOR,
    )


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


def _contexts():
    scope = ResolvedScope(
        scope_id="scope", targets=[PinnedKBTarget(kb_id="kb", version_id="v1")]
    )
    access = AccessScope(
        principal_id="p", kb_ids=["kb"], allowed_policies=[InferencePolicy.LOCAL_ONLY]
    )
    inference = InferenceSelection(policy=InferencePolicy.LOCAL_ONLY)
    pinned = PinnedRequestContext(
        session_id="session",
        answer_id="answer",
        principal_id="p",
        scope_revision=1,
        inference_revision=1,
        effective_selection=EffectiveSelection(selection=AutoSelection(), source="request"),
        effective_inference=EffectiveInference(
            selection=inference, profile_revision="rev-1", source="request"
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
        effective_inference=pinned.effective_inference,
        access=access,
        current_segment_id="segment",
    )
    binding = InferenceBinding(
        binding_id="binding",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[
            _role(ModelRole.GENERATOR),
            _role(ModelRole.SUPPORT_CHECKER),
            _role(ModelRole.TOKEN_COUNTER),
        ],
    )
    return scope, pinned, context, binding


def _service(retriever: Retriever, reader: Reader) -> QAService:
    return QAService(
        router=object(),
        retriever=retriever,
        context_builder=ContextBuilder(token_counter=Counter()),
        evidence_guard=EvidenceGuard(snapshots=reader, support_checker=Checker()),
        generator=Generator(),
        evidence_reader=reader,
    )


def _generation(question: str, binding: InferenceBinding) -> GenerationRequest:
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


@pytest.mark.asyncio
async def test_anaphoric_question_is_sufficient_with_a_rewritten_evidence_query() -> None:
    reader, retriever = Reader(), Retriever()
    scope, pinned, context, binding = _contexts()
    service = _service(retriever, reader)
    selected = SelectedRetrieval(
        question="它呢？",
        scope=scope,
        binding_id=binding.binding_id,
        hits=(_hit(),),
    )

    events = [
        event
        async for event in service.answer_selected(
            _generation("它呢？", binding),
            context,
            pinned,
            binding,
            selected,
            retrieval_question="数据库连接池容量上限的配置步骤",
        )
    ]

    assert events[-1].event == "answer.completed"
    assert events[-1].data.answer.question == "它呢？"
    assert events[-1].data.answer.status == AnswerTerminal.COMPLETED


@pytest.mark.asyncio
async def test_without_a_rewritten_query_the_original_question_still_decides() -> None:
    reader, retriever = Reader(), Retriever()
    scope, pinned, context, binding = _contexts()
    service = _service(retriever, reader)
    selected = SelectedRetrieval(
        question="它呢？",
        scope=scope,
        binding_id=binding.binding_id,
        hits=(_hit(),),
    )

    events = [
        event
        async for event in service.answer_selected(
            _generation("它呢？", binding), context, pinned, binding, selected
        )
    ]

    # Zero topical overlap with the anaphoric question: refused, as before.
    assert events[-1].event == "answer.refused"
