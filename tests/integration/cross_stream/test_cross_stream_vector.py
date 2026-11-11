"""Real vector snapshot -> A2 answer path with fake model outputs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kb_management.chunking import Chunker
from kb_management.indexing import BuildRequest, IndexBuilder, SnapshotPublisher
from kb_management.parsers import ParserRegistry
from kb_management.service import KBService
from qa_assistant.context import ContextBuilder
from qa_assistant.evidence import EvidenceGuard
from qa_assistant.retrieval import FederatedRetriever, HybridRetriever
from qa_assistant.service import QAService
from qa_contracts.answers import (
    DraftFragment,
    GenerationRequest,
    PinnedAnswerContext,
    PinnedRequestContext,
    validate_answer_event_sequence_v2,
)
from qa_contracts.knowledge import ChunkProfile, CreateKB, Revision
from qa_contracts.models import (
    CandidateEmbedder,
    EffectiveInference,
    EmbeddingProfile,
    ExecutionLocation,
    InferenceBinding,
    InferencePolicy,
    InferenceSelection,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_contracts.operations import AccessScope
from qa_contracts.selection import (
    EffectiveSelection,
    ExplicitSelection,
    KBTarget,
    PinnedKBTarget,
    ResolvedScope,
)
from qa_infrastructure.indexes import BM25Index, DenseIndex
from qa_infrastructure.repositories import (
    SQLiteContentRepository,
    SQLiteKnowledgeRepository,
    SQLiteSnapshotRepository,
    SQLiteSourceRepository,
)
from qa_infrastructure.snapshots import (
    FileSnapshotStore,
    PublishedRevisionEvidenceReader,
    PublishedSnapshotReader,
    SnapshotCitationMetadataWriter,
)
from qa_infrastructure.sqlite import SQLiteStore

_DIGEST = "sha256:" + "f" * 64
_QUESTION = "安装步骤"


def _identity(model_id: str) -> ModelIdentity:
    return ModelIdentity(
        model_id=model_id,
        exact_tag=f"{model_id}:1",
        digest=_DIGEST,
        identity_status="resolved",
        runtime_target_id="local",
    )


def _role(role: ModelRole, model_id: str) -> RoleBinding:
    return RoleBinding(
        role=role,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=_identity(model_id),
        location=ExecutionLocation.LOCAL,
        runtime_target_id="local",
    )


class FakeEmbedder:
    def __init__(self) -> None:
        self.calls = []

    async def embed(self, texts, profile, binding):
        self.calls.append((tuple(texts), profile.fingerprint(), binding.role))
        return [[1.0, 0.0] for _ in texts]


class FakeSupportChecker:
    async def check(self, sentence, chunks, binding):
        return bool(sentence.strip() and chunks)


class FakeGenerator:
    def __init__(self, citation_ids: list[str]) -> None:
        self._citation_ids = citation_ids

    def stream(self, request, binding):
        async def _stream():
            yield DraftFragment(
                text=json.dumps(
                    {"text": "下载安装包。", "citation_ids": self._citation_ids},
                    ensure_ascii=False,
                )
                + "\n"
            )

        return _stream()


class TokenCounter:
    async def count(self, request, binding):
        return len(request.prompt.split())


@pytest.mark.asyncio
async def test_vector_snapshot_is_available_to_answer_retrieval(tmp_path: Path) -> None:
    database = tmp_path / "var" / "qa.sqlite3"
    creating = SQLiteStore(database)
    await creating.migrate("head")
    await creating.close()
    store = SQLiteStore(database)
    await store.open()
    try:
        knowledge = SQLiteKnowledgeRepository(store)
        sources = SQLiteSourceRepository(store)
        content = SQLiteContentRepository(store)
        snapshots = SQLiteSnapshotRepository(store)
        files = FileSnapshotStore(tmp_path / "var" / "snapshots")
        index_root = tmp_path / "var" / "indexes"
        kb = await KBService(knowledge=knowledge).create(
            CreateKB(name="产品", description="安装说明")
        )
        await content.append_revision(
            "doc-vector",
            Revision(
                revision_id="rev-vector",
                document_id="doc-vector",
                normalized_text="安装步骤：下载安装包并运行安装程序。",
            ),
            None,
            kb_id=kb.kb_id,
            title="install.md",
        )
        profile = EmbeddingProfile(
            profile_key="vector-v1",
            model_id="embedder",
            digest=_DIGEST,
            dimension=2,
            normalized=True,
            preprocessing="nfkc",
            truncation_tokens=128,
            truncation_policy="truncate",
            identity=_identity("embedder"),
        )
        embedder = FakeEmbedder()
        builder = IndexBuilder(
            knowledge=knowledge,
            sources=sources,
            content=content,
            snapshots=snapshots,
            files=files,
            parser=ParserRegistry(),
            splitter=Chunker(),
            keyword_writer=BM25Index(index_root),
            chunk_profile=ChunkProfile(target_tokens=120, overlap_tokens=20),
            store=store,
            citation_metadata_writer=SnapshotCitationMetadataWriter(knowledge=knowledge),
            vector_writer=DenseIndex(index_root),
            embedder=embedder,
            embedding_profile=profile,
            embedding_binding=_role(ModelRole.EMBEDDER, "embedder"),
        )
        outcome = await builder.build(BuildRequest(kb_id=kb.kb_id))
        assert outcome.failed is False, outcome.reason
        assert outcome.snapshot is not None
        assert outcome.snapshot.vector_index == "present"
        await SnapshotPublisher(
            knowledge=knowledge, snapshots=snapshots, files=files
        ).publish(outcome.snapshot.version_id, None)
        reader = PublishedSnapshotReader(
            store=store, files=files, knowledge=knowledge, snapshots=snapshots
        )
        evidence = PublishedRevisionEvidenceReader(reader)
        retriever = FederatedRetriever(
            retriever=HybridRetriever(
                keyword_reader=BM25Index(index_root),
                vector_reader=DenseIndex(index_root),
                embedder=embedder,
                evidence_reader=evidence,
            ),
            snapshots=reader,
            embedder=embedder,
        )
        access = AccessScope(
            principal_id="p",
            kb_ids=[kb.kb_id],
            allowed_policies=[InferencePolicy.LOCAL_ONLY],
        )
        scope = ResolvedScope(
            scope_id="vector-scope",
            targets=[
                PinnedKBTarget(kb_id=kb.kb_id, version_id=outcome.snapshot.version_id)
            ],
        )
        hits = await retriever.retrieve(
            _QUESTION,
            scope,
            InferenceBinding(
                binding_id="fixture-binding",
                policy=InferencePolicy.LOCAL_ONLY,
                candidate_embedders=[
                    CandidateEmbedder(
                        kb_id=kb.kb_id,
                        version_id=outcome.snapshot.version_id,
                        fingerprint=profile.fingerprint(),
                        binding=_role(ModelRole.EMBEDDER, "embedder"),
                    )
                ],
            ),
            5,
            access=access,
        )
        assert hits
        binding = InferenceBinding(
            binding_id="fixture-binding",
            policy=InferencePolicy.LOCAL_ONLY,
            roles=[
                _role(ModelRole.GENERATOR, "generator"),
                _role(ModelRole.SUPPORT_CHECKER, "support"),
                _role(ModelRole.TOKEN_COUNTER, "counter"),
            ],
            candidate_embedders=[
                CandidateEmbedder(
                    kb_id=kb.kb_id,
                    version_id=outcome.snapshot.version_id,
                    fingerprint=profile.fingerprint(),
                    binding=_role(ModelRole.EMBEDDER, "embedder"),
                )
            ],
        )
        service = QAService(
            router=object(),
            retriever=retriever,
            context_builder=ContextBuilder(token_counter=TokenCounter()),
            evidence_guard=EvidenceGuard(snapshots=reader, support_checker=FakeSupportChecker()),
            generator=FakeGenerator([hits[0].chunk_id]),
            evidence_reader=evidence,
            top_k=5,
        )
        selection = ExplicitSelection(
            targets=[KBTarget(kb_id=kb.kb_id, version_id=outcome.snapshot.version_id)]
        )
        inference = InferenceSelection(policy=InferencePolicy.LOCAL_ONLY)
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
            resolved_scope=scope,
            effective_inference=pinned.effective_inference,
            access=access,
            current_segment_id="segment",
        )
        generation = GenerationRequest(
            generation_id="call",
            answer_id="answer",
            session_id="session",
            scope_revision=1,
            inference_revision=1,
            binding_id=binding.binding_id,
            question=_QUESTION,
            prompt="opaque",
        )
        events = [
            event
            async for event in service.answer(
                generation, answer_context, pinned, scope, binding
            )
        ]
        validate_answer_event_sequence_v2(events, require_terminal=True)
        assert events[-1].event == "answer.completed"
        assert events[-1].data.answer.citations[0].version_id == outcome.snapshot.version_id
    finally:
        await store.close()
