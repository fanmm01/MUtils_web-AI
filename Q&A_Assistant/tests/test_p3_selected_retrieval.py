"""One selected retrieval feeds both search and answer without a second fetch."""

from __future__ import annotations

import pytest

from qa_assistant.context import ContextBuilder
from qa_assistant.evidence import EvidenceGuard
from qa_assistant.selection_retrieval import SelectedRetrieval
from qa_assistant.service import QAService
from qa_contracts.answers import (
    CitationMetadata,
    DraftFragment,
    GenerationRequest,
    Hit,
    PinnedAnswerContext,
    PinnedRequestContext,
    SearchRequest,
)
from qa_contracts.errors import PermissionDenied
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
    EffectiveSelection,
    ExplicitSelection,
    KBTarget,
    PinnedKBTarget,
    ResolvedScope,
)

_DIGEST = "sha256:" + "7" * 64
_TEXT = "The pool supports four connections."


class FakeRouter:
    def __init__(self, result):
        self._result = result

    async def prepare(self, *args):
        raise AssertionError("prepare is not used in this test")

    async def select(self, *args):
        return self._result


class CountingRetriever:
    def __init__(self, hits):
        self.hits = hits
        self.calls = 0

    async def retrieve(self, *args, **kwargs):
        self.calls += 1
        return list(self.hits)


class Reader:
    def __init__(self, chunk):
        self.chunk = chunk

    async def load_chunks(self, chunk_ids, scope, access):
        return [self.chunk] if self.chunk.chunk_id in chunk_ids else []

    async def load_revision(self, revision_id, scope, access):
        return Revision(
            revision_id=revision_id,
            document_id="doc",
            normalized_text=self.chunk.text,
        )

    async def load_citation_metadata(self, revision_id, scope, access):
        revision = await self.load_revision(revision_id, scope, access)
        return CitationMetadata(
            revision_id=revision_id,
            revision_digest=revision.digest(),
            kb_name="Product",
            document_title="Guide",
        )


class SupportChecker:
    async def check(self, sentence, chunks, binding):
        return True


class Generator:
    async def stream(self, request, binding):
        yield DraftFragment(
            text='{"text": "Four connections.", "citation_ids": ["chunk-a"]}\n'
        )


class TokenCounter:
    async def count(self, request, binding):
        return len(request.prompt.split())


def _role(role: ModelRole, model_id: str) -> RoleBinding:
    return RoleBinding(
        role=role,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=ModelIdentity(
            model_id=model_id,
            exact_tag=f"{model_id}:1",
            digest=_DIGEST,
            identity_status="resolved",
            runtime_target_id="local",
        ),
        runtime_target_id="local",
    )


def _chunk() -> Chunk:
    import hashlib

    return Chunk(
        chunk_id="chunk-a",
        kb_id="kb-a",
        version_id="v1",
        revision_id="revision-a",
        content_hash=hashlib.sha256(_TEXT.encode()).hexdigest(),
        text=_TEXT,
        locator=Locator(kind=LocatorKind.TEXT_LINES, start_line=1, end_line=1),
        ordinal=0,
    )


def _hit(chunk: Chunk) -> Hit:
    return Hit(
        kb_id=chunk.kb_id,
        version_id=chunk.version_id,
        revision_id=chunk.revision_id,
        content_hash=chunk.content_hash,
        chunk_id=chunk.chunk_id,
        text=chunk.text,
        score=1.0,
        locator=chunk.locator,
    )


def _contexts():
    selection = ExplicitSelection(targets=[KBTarget(kb_id="kb-a", version_id="v1")])
    inference = InferenceSelection(policy=InferencePolicy.LOCAL_ONLY)
    access = AccessScope(
        principal_id="p",
        kb_ids=["kb-a"],
        allowed_policies=[InferencePolicy.LOCAL_ONLY],
    )
    search_pinned = PinnedRequestContext(
        principal_id="p",
        scope_revision=1,
        inference_revision=1,
        effective_selection=EffectiveSelection(selection=selection, source="request"),
        effective_inference=EffectiveInference(
            selection=inference, profile_revision="profile-r1", source="request"
        ),
        access=access,
    )
    pinned = PinnedRequestContext(
        session_id="session",
        answer_id="answer",
        principal_id="p",
        scope_revision=1,
        inference_revision=1,
        effective_selection=EffectiveSelection(selection=selection, source="request"),
        effective_inference=EffectiveInference(
            selection=inference, profile_revision="profile-r1", source="request"
        ),
        access=access,
    )
    answer_context = PinnedAnswerContext(
        session_id="session",
        answer_id="answer",
        scope_revision=1,
        inference_revision=1,
        principal_id="p",
        resolved_scope=ResolvedScope(
            scope_id="selected", targets=[PinnedKBTarget(kb_id="kb-a", version_id="v1")]
        ),
        effective_inference=pinned.effective_inference,
        access=access,
        current_segment_id="segment",
    )
    binding = InferenceBinding(
        binding_id="binding",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[
            _role(ModelRole.GENERATOR, "generator"),
            _role(ModelRole.SUPPORT_CHECKER, "support"),
            _role(ModelRole.TOKEN_COUNTER, "counter"),
        ],
    )
    return selection, inference, access, search_pinned, pinned, answer_context, binding


def _service(retriever: CountingRetriever) -> QAService:
    chunk = _chunk()
    reader = Reader(chunk)
    return QAService(
        router=FakeRouter(None),
        retriever=retriever,
        context_builder=ContextBuilder(token_counter=TokenCounter()),
        evidence_guard=EvidenceGuard(snapshots=reader, support_checker=SupportChecker()),
        generator=Generator(),
        evidence_reader=reader,
        top_k=5,
    )


@pytest.mark.asyncio
async def test_selected_retrieval_is_one_fetch_and_feeds_search_and_answer() -> None:
    chunk = _chunk()
    retriever = CountingRetriever([_hit(chunk)])
    service = _service(retriever)
    selection, inference, access, search_pinned, pinned, answer_context, binding = _contexts()
    selected = SelectedRetrieval(
        question="How many connections?",
        scope=answer_context.resolved_scope,
        binding_id=binding.binding_id,
        hits=(_hit(chunk),),
    )

    search = await service.search_selected(
        SearchRequest(
            question="How many connections?",
            selection=selection,
            inference=inference,
        ),
        search_pinned,
        selected,
        binding,
    )
    assert search.hits == [_hit(chunk)]
    assert retriever.calls == 0

    generation = GenerationRequest(
        generation_id="call",
        answer_id="answer",
        session_id="session",
        scope_revision=1,
        inference_revision=1,
        binding_id=binding.binding_id,
        question="How many connections?",
        prompt="opaque",
    )
    events = [
        event
        async for event in service.answer_selected(
            generation, answer_context, pinned, binding, selected
        )
    ]
    assert events[-1].event == "answer.completed"
    assert retriever.calls == 0


@pytest.mark.asyncio
async def test_selected_retrieval_rejects_changed_binding_or_unauthorized_kb() -> None:
    chunk = _chunk()
    retriever = CountingRetriever([_hit(chunk)])
    service = _service(retriever)
    selection, inference, access, search_pinned, pinned, answer_context, binding = _contexts()
    selected = SelectedRetrieval(
        question="How many connections?",
        scope=answer_context.resolved_scope,
        binding_id="other-binding",
        hits=(_hit(chunk),),
    )
    with pytest.raises(ValueError, match="different inference binding"):
        await service.search_selected(
            SearchRequest(
                question="How many connections?",
                selection=selection,
                inference=inference,
            ),
            search_pinned,
            selected,
            binding,
        )

    denied = SelectedRetrieval(
        question="How many connections?",
        scope=answer_context.resolved_scope,
        binding_id=binding.binding_id,
        hits=(_hit(chunk),),
    )
    with pytest.raises(PermissionDenied):
        denied.validate_for(
            "How many connections?",
            denied.scope,
            binding.binding_id,
            [],
        )
