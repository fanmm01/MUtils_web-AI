"""Real published snapshot plus A2 answer orchestration (model calls are fake)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kb_management.chunking import Chunker
from kb_management.imports import FileResolver, ImportService
from kb_management.indexing import IndexBuilder, SnapshotPublisher
from kb_management.parsers import ParserRegistry
from kb_management.service import KBService
from qa_assistant.context import ContextBuilder
from qa_assistant.evidence import EvidenceGuard
from qa_assistant.retrieval import FederatedRetriever, HybridRetriever
from qa_assistant.selection_retrieval import SelectedRetrieval
from qa_assistant.service import QAService
from qa_contracts.answers import (
    DraftFragment,
    GenerationRequest,
    PinnedAnswerContext,
    PinnedRequestContext,
    validate_answer_event_sequence_v2,
)
from qa_contracts.knowledge import (
    ChunkProfile,
    CreateKB,
    ImportPreviewRequest,
    ImportRequest,
    ManifestFile,
    Source,
    SourceManifest,
)
from qa_contracts.models import (
    EffectiveInference,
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
from qa_infrastructure.indexes import BM25Index
from qa_infrastructure.repositories import (
    SQLiteContentRepository,
    SQLiteImportPreviewRepository,
    SQLiteJobRepository,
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

_DIGEST = "sha256:" + "e" * 64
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


class FakeSupportChecker:
    async def check(self, sentence, chunks, binding):
        return bool(sentence.strip() and chunks)


class FakeGenerator:
    def __init__(self, citation_ids: list[str]) -> None:
        self._citation_ids = citation_ids

    def stream(self, request, binding):
        async def _stream():
            for text in ["下载安装包。", "运行安装程序。"]:
                yield DraftFragment(
                    text=json.dumps(
                        {"text": text, "citation_ids": self._citation_ids},
                        ensure_ascii=False,
                    )
                    + "\n"
                )

        return _stream()


class TokenCounter:
    async def count(self, request, binding):
        return len(request.prompt.split())


@pytest.fixture()
async def wired(tmp_path: Path):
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
        jobs = SQLiteJobRepository(store)
        previews = SQLiteImportPreviewRepository(store)
        files = FileSnapshotStore(tmp_path / "var" / "snapshots")
        index_root = tmp_path / "var" / "indexes"
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        text = "# 安装步骤\n\n下载安装包并运行安装程序。\n"
        (corpus / "install.md").write_text(text, encoding="utf-8")
        kb = await KBService(knowledge=knowledge).create(
            CreateKB(name="产品", description="安装说明")
        )
        await sources.put(
            Source(
                source_id="src1", kb_id=kb.kb_id, kind="local_root", root_id="root1",
                display_name="corpus", revision="r1",
            ),
            None,
        )
        payload = (corpus / "install.md").read_bytes()
        manifest = SourceManifest(
            source_id="src1",
            files=[
                ManifestFile(
                    relative_path="install.md",
                    digest=__import__("hashlib").sha256(payload).hexdigest(),
                    size=len(payload),
                )
            ],
            scan_scope="full",
            scan_status="succeeded",
            complete=True,
        )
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
        )
        imports = ImportService(
            knowledge=knowledge,
            sources=sources,
            previews=previews,
            jobs=jobs,
            builder=builder,
            files=FileResolver({"src1": corpus}),
            local_roots={"root1": corpus},
            upload_root=tmp_path / "var" / "uploads",
        )
        preview = await imports.preview(
            ImportPreviewRequest(kb_id=kb.kb_id, source_id="src1"), manifest
        )
        job = await imports.apply(
            ImportRequest(
                kb_id=kb.kb_id,
                source_id="src1",
                expected_preview_hash=preview.preview_hash,
            ),
            manifest,
        )
        outcome = await imports.execute(
            job, files=FileResolver({"src1": corpus}).resolve("src1", manifest)
        )
        assert outcome.failed is False, outcome.reason
        await SnapshotPublisher(
            knowledge=knowledge, snapshots=snapshots, files=files
        ).publish(outcome.snapshot.version_id, None)
        reader = PublishedSnapshotReader(
            store=store, files=files, knowledge=knowledge, snapshots=snapshots
        )
        evidence = PublishedRevisionEvidenceReader(reader)
        retriever = FederatedRetriever(
            retriever=HybridRetriever(
                keyword_reader=BM25Index(index_root), evidence_reader=evidence
            ),
            snapshots=reader,
        )
        publish_scope = ResolvedScope(
            scope_id="fixture-scope",
            targets=[
                PinnedKBTarget(
                    kb_id=kb.kb_id, version_id=outcome.snapshot.version_id
                )
            ],
        )
        access = AccessScope(principal_id="p", kb_ids=[kb.kb_id])
        real_hits = await retriever.retrieve(
            _QUESTION,
            publish_scope,
            InferenceBinding(
                binding_id="fixture-binding", policy=InferencePolicy.LOCAL_ONLY
            ),
            5,
            access=access,
        )
        assert real_hits
        service = QAService(
            router=object(),
            retriever=retriever,
            context_builder=ContextBuilder(token_counter=TokenCounter()),
            evidence_guard=EvidenceGuard(snapshots=reader, support_checker=FakeSupportChecker()),
            generator=FakeGenerator([real_hits[0].chunk_id]),
            evidence_reader=evidence,
            top_k=5,
        )
        yield kb, outcome.snapshot, reader, service, tuple(real_hits)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_answer_uses_real_published_snapshot_and_immutable_citations(wired) -> None:
    kb, snapshot, _, service, real_hits = wired
    access = AccessScope(
        principal_id="p",
        kb_ids=[kb.kb_id],
        allowed_policies=[InferencePolicy.LOCAL_ONLY],
    )
    selection = ExplicitSelection(
        targets=[KBTarget(kb_id=kb.kb_id, version_id=snapshot.version_id)]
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
    scope = ResolvedScope(
        scope_id="scope",
        targets=[PinnedKBTarget(kb_id=kb.kb_id, version_id=snapshot.version_id)],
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
    binding = InferenceBinding(
        binding_id="binding",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[
            _role(ModelRole.GENERATOR, "generator"),
            _role(ModelRole.SUPPORT_CHECKER, "support"),
            _role(ModelRole.TOKEN_COUNTER, "counter"),
        ],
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

    selected = SelectedRetrieval(
        question=_QUESTION,
        scope=scope,
        binding_id=binding.binding_id,
        hits=real_hits,
    )
    events = [
        event
        async for event in service.answer_selected(
            generation, answer_context, pinned, binding, selected
        )
    ]

    validate_answer_event_sequence_v2(events, require_terminal=True)
    assert events[-1].event == "answer.completed"
    assert events[-1].data.answer.citations
    assert all(
        citation.version_id == snapshot.version_id
        for citation in events[-1].data.answer.citations
    )
