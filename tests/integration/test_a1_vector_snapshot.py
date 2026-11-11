"""Real A1 builder vector snapshot -> A2 dense scope integration."""

from __future__ import annotations

from pathlib import Path

import pytest

from kb_management.chunking import Chunker
from kb_management.indexing import BuildRequest, IndexBuilder, SnapshotPublisher
from kb_management.parsers import ParserRegistry
from kb_management.service import KBService
from qa_contracts.knowledge import (
    ChunkProfile,
    CreateKB,
    Revision,
    SnapshotState,
)
from qa_contracts.models import (
    EmbeddingProfile,
    ExecutionLocation,
    InferencePolicy,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_contracts.operations import AccessScope
from qa_contracts.selection import PinnedKBTarget, ResolvedScope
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
)
from qa_infrastructure.sqlite import SQLiteStore

_DIGEST = "sha256:" + "d" * 64


class FakeEmbedder:
    def __init__(self) -> None:
        self.calls = []

    async def embed(self, texts, profile, binding):
        self.calls.append((tuple(texts), profile.fingerprint(), binding.role))
        return [[1.0, 0.0] for _ in texts]


def _profile() -> EmbeddingProfile:
    identity = ModelIdentity(
        model_id="fake-embed",
        exact_tag="fake-embed:1",
        digest=_DIGEST,
        identity_status="resolved",
        runtime_target_id="local",
    )
    return EmbeddingProfile(
        profile_key="fake-v1",
        model_id=identity.model_id,
        digest=identity.digest,
        dimension=2,
        normalized=True,
        preprocessing="nfkc",
        truncation_tokens=128,
        truncation_policy="truncate",
        identity=identity,
    )


@pytest.mark.asyncio
async def test_vector_snapshot_is_persisted_and_readable_by_a2_scope(tmp_path: Path) -> None:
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
        dense = DenseIndex(index_root)
        embedder = FakeEmbedder()
        profile = _profile()
        binding = RoleBinding(
            role=ModelRole.EMBEDDER,
            policy=InferencePolicy.LOCAL_ONLY,
            identity=profile.identity,
            location=ExecutionLocation.LOCAL,
            runtime_target_id="local",
        )
        kb = await KBService(knowledge=knowledge).create(
            CreateKB(name="向量库", description="向量快照")
        )
        await content.append_revision(
            "doc-vector",
            Revision(
                revision_id="rev-vector",
                document_id="doc-vector",
                normalized_text="向量检索的说明文本。",
            ),
            None,
            kb_id=kb.kb_id,
            title="向量文档",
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
            vector_writer=dense,
            embedder=embedder,
            embedding_profile=profile,
            embedding_binding=binding,
        )

        outcome = await builder.build(BuildRequest(kb_id=kb.kb_id))

        assert outcome.failed is False, outcome.reason
        snapshot = outcome.snapshot
        assert snapshot is not None
        assert snapshot.state == SnapshotState.READY
        assert snapshot.vector_index == "present"
        assert snapshot.vector_index_ref
        assert snapshot.embedding_fingerprint == profile
        assert embedder.calls
        assert embedder.calls[0][2] == ModelRole.EMBEDDER
        await SnapshotPublisher(
            knowledge=knowledge, snapshots=snapshots, files=files
        ).publish(snapshot.version_id, None)
        reader = PublishedSnapshotReader(
            store=store, files=files, knowledge=knowledge, snapshots=snapshots
        )
        target = PinnedKBTarget(kb_id=kb.kb_id, version_id=snapshot.version_id)
        access = AccessScope(principal_id="p", kb_ids=[kb.kb_id])
        scope = await reader.search_scope(target, access)
        assert scope.vector_index_ref == snapshot.vector_index_ref
        assert scope.embedding_fingerprint == profile
        hits = await dense.search_authorized(
            [1.0, 0.0],
            scope,
            3,
            resolved_scope=ResolvedScope(scope_id="vector-scope", targets=[target]),
            access=access,
            evidence_reader=PublishedRevisionEvidenceReader(reader),
        )
        assert hits
        assert hits[0].chunk_id
    finally:
        await store.close()


class PartiallyFailingEmbedder(FakeEmbedder):
    """Rejects the first chunk like a local runtime that returns a NaN vector."""

    async def embed_partial(self, texts, profile, binding):
        self.calls.append((tuple(texts), profile.fingerprint(), binding.role))
        return [[1.0, 0.0] for _ in texts[1:]], [0]


@pytest.mark.asyncio
async def test_unembeddable_chunk_keeps_keyword_coverage_and_is_reported(
    tmp_path: Path,
) -> None:
    """One rejected chunk must not discard the whole snapshot or hide itself."""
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
        profile = _profile()
        binding = RoleBinding(
            role=ModelRole.EMBEDDER,
            policy=InferencePolicy.LOCAL_ONLY,
            identity=profile.identity,
            location=ExecutionLocation.LOCAL,
            runtime_target_id="local",
        )
        kb = await KBService(knowledge=knowledge).create(CreateKB(name="部分向量"))
        await content.append_revision(
            "doc-partial",
            Revision(
                revision_id="rev-partial",
                document_id="doc-partial",
                normalized_text="第一段无法嵌入的文本。\n\n第二段可以正常嵌入的文本。",
            ),
            None,
            kb_id=kb.kb_id,
            title="部分文档",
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
            chunk_profile=ChunkProfile(target_tokens=3, overlap_tokens=1),
            store=store,
            vector_writer=DenseIndex(index_root),
            embedder=PartiallyFailingEmbedder(),
            embedding_profile=profile,
            embedding_binding=binding,
        )

        outcome = await builder.build(BuildRequest(kb_id=kb.kb_id))

        assert outcome.failed is False, outcome.reason
        assert outcome.snapshot is not None
        assert outcome.snapshot.vector_index == "present"
        skipped = [item for item in outcome.diagnostics if item.status == "skipped"]
        assert skipped, outcome.diagnostics
        assert "keyword search still covers" in skipped[0].message
    finally:
        await store.close()


class FullyRejectingEmbedder(FakeEmbedder):
    """Rejects every input the way a local runtime does for non-finite vectors."""

    async def embed_partial(self, texts, profile, binding):
        self.calls.append((tuple(texts), profile.fingerprint(), binding.role))
        return [], list(range(len(texts)))


class SystemicFailureEmbedder(FakeEmbedder):
    """A transport outage must not be mistaken for unembeddable text."""

    async def embed_partial(self, texts, profile, binding):
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable("embedding runtime is down")


@pytest.mark.asyncio
async def test_every_rejected_vector_keeps_a_legal_keyword_only_snapshot(
    tmp_path: Path,
) -> None:
    """A fully rejected embedding batch must not build an empty vector batch."""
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
        profile = _profile()
        binding = RoleBinding(
            role=ModelRole.EMBEDDER,
            policy=InferencePolicy.LOCAL_ONLY,
            identity=profile.identity,
            location=ExecutionLocation.LOCAL,
            runtime_target_id="local",
        )
        kb = await KBService(knowledge=knowledge).create(CreateKB(name="全拒向量"))
        await content.append_revision(
            "doc-full",
            Revision(
                revision_id="rev-full",
                document_id="doc-full",
                normalized_text="第一段文本。\n\n第二段文本。",
            ),
            None,
            kb_id=kb.kb_id,
            title="全拒文档",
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
            chunk_profile=ChunkProfile(target_tokens=3, overlap_tokens=1),
            store=store,
            vector_writer=DenseIndex(index_root),
            embedder=FullyRejectingEmbedder(),
            embedding_profile=profile,
            embedding_binding=binding,
        )

        outcome = await builder.build(BuildRequest(kb_id=kb.kb_id))

        assert outcome.failed is False, outcome.reason
        snapshot = outcome.snapshot
        assert snapshot is not None
        assert snapshot.vector_index == "absent"
        assert snapshot.vector_index_ref is None
        assert snapshot.embedding_fingerprint is None
        # The keyword index remains what makes the text searchable.
        assert snapshot.keyword_index_ref
        messages = [item.message for item in outcome.diagnostics]
        assert any("keyword search only" in message for message in messages), messages
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_a_systemic_embedding_failure_still_fails_the_build(
    tmp_path: Path,
) -> None:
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
        profile = _profile()
        binding = RoleBinding(
            role=ModelRole.EMBEDDER,
            policy=InferencePolicy.LOCAL_ONLY,
            identity=profile.identity,
            location=ExecutionLocation.LOCAL,
            runtime_target_id="local",
        )
        kb = await KBService(knowledge=knowledge).create(CreateKB(name="系统故障"))
        await content.append_revision(
            "doc-down",
            Revision(
                revision_id="rev-down",
                document_id="doc-down",
                normalized_text="系统故障时不应生成快照。",
            ),
            None,
            kb_id=kb.kb_id,
            title="故障文档",
        )
        builder = IndexBuilder(
            knowledge=knowledge,
            sources=sources,
            content=content,
            snapshots=snapshots,
            files=files,
            parser=ParserRegistry(),
            splitter=Chunker(),
            keyword_writer=BM25Index(tmp_path / "var" / "indexes"),
            chunk_profile=ChunkProfile(target_tokens=3, overlap_tokens=1),
            store=store,
            vector_writer=DenseIndex(tmp_path / "var" / "indexes"),
            embedder=SystemicFailureEmbedder(),
            embedding_profile=profile,
            embedding_binding=binding,
        )

        from qa_contracts.errors import ProviderUnavailable

        # A transport/guard outage is not "unembeddable text": it propagates so
        # the job fails instead of publishing a half-claimed snapshot.
        with pytest.raises(ProviderUnavailable, match="embedding runtime is down"):
            await builder.build(BuildRequest(kb_id=kb.kb_id))
        assert await snapshots.list(kb.kb_id) == []
    finally:
        await store.close()
