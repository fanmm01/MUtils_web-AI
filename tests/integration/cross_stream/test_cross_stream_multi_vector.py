"""Two real vector snapshots with different embedding profiles merged by text score."""

from __future__ import annotations

from pathlib import Path

import pytest

from kb_management.chunking import Chunker
from kb_management.indexing import BuildRequest, IndexBuilder, SnapshotPublisher
from kb_management.parsers import ParserRegistry
from kb_management.service import KBService
from qa_assistant.retrieval import FederatedRetriever, HybridRetriever
from qa_contracts.answers import Hit
from qa_contracts.knowledge import ChunkProfile, CreateKB, Revision
from qa_contracts.models import (
    CandidateEmbedder,
    EmbeddingProfile,
    ExecutionLocation,
    InferenceBinding,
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
    SnapshotCitationMetadataWriter,
)
from qa_infrastructure.sqlite import SQLiteStore


class MultiProfileEmbedder:
    def __init__(self) -> None:
        self.calls = []

    async def embed(self, texts, profile, binding):
        self.calls.append((profile.profile_key, binding.identity.model_id))
        vector = [1.0, 0.0] if profile.dimension == 2 else [1.0, 0.0, 0.0]
        return [vector for _ in texts]


def _profile(key: str, dimension: int) -> EmbeddingProfile:
    identity = ModelIdentity(
        model_id=f"embed-{key}",
        exact_tag=f"embed-{key}:1",
        digest="sha256:" + ("1" if dimension == 2 else "2") * 64,
        identity_status="resolved",
        runtime_target_id="local",
    )
    return EmbeddingProfile(
        profile_key=key,
        model_id=identity.model_id,
        digest=identity.digest,
        dimension=dimension,
        normalized=True,
        preprocessing="nfkc",
        truncation_tokens=128,
        truncation_policy="truncate",
        identity=identity,
    )


def _role(profile: EmbeddingProfile) -> RoleBinding:
    return RoleBinding(
        role=ModelRole.EMBEDDER,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=profile.identity,
        location=ExecutionLocation.LOCAL,
        runtime_target_id="local",
    )


async def _build_kb(
    *,
    store: SQLiteStore,
    knowledge: SQLiteKnowledgeRepository,
    sources: SQLiteSourceRepository,
    content: SQLiteContentRepository,
    snapshots: SQLiteSnapshotRepository,
    files: FileSnapshotStore,
    index_root: Path,
    name: str,
    text: str,
    profile: EmbeddingProfile,
    embedder: MultiProfileEmbedder,
) -> tuple[str, str]:
    kb = await KBService(knowledge=knowledge).create(
        CreateKB(name=name, description=text)
    )
    await content.append_revision(
        f"doc-{kb.kb_id}",
        Revision(
            revision_id=f"rev-{kb.kb_id}",
            document_id=f"doc-{kb.kb_id}",
            normalized_text=text,
        ),
        None,
        kb_id=kb.kb_id,
        title=name,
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
        vector_writer=DenseIndex(index_root),
        embedder=embedder,
        embedding_profile=profile,
        embedding_binding=_role(profile),
    )
    outcome = await builder.build(BuildRequest(kb_id=kb.kb_id))
    assert outcome.failed is False, outcome.reason
    assert outcome.snapshot is not None
    await SnapshotPublisher(
        knowledge=knowledge, snapshots=snapshots, files=files
    ).publish(outcome.snapshot.version_id, None)
    return kb.kb_id, outcome.snapshot.version_id


@pytest.mark.asyncio
async def test_two_real_vector_profiles_use_separate_embeddings_and_shared_text_scores(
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
        index_root = tmp_path / "var" / "indexes"
        profile_a, profile_b = _profile("a", 2), _profile("b", 3)
        embedder = MultiProfileEmbedder()
        kb_a, version_a = await _build_kb(
            store=store, knowledge=knowledge, sources=sources, content=content,
            snapshots=snapshots, files=files, index_root=index_root,
            name="产品安装", text="安装步骤和配置方法。", profile=profile_a, embedder=embedder,
        )
        kb_b, version_b = await _build_kb(
            store=store, knowledge=knowledge, sources=sources, content=content,
            snapshots=snapshots, files=files, index_root=index_root,
            name="运维故障", text="服务故障排查步骤。", profile=profile_b, embedder=embedder,
        )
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
        scope = ResolvedScope(
            scope_id="multi-profile",
            targets=[
                PinnedKBTarget(kb_id=kb_a, version_id=version_a),
                PinnedKBTarget(kb_id=kb_b, version_id=version_b),
            ],
        )
        binding = InferenceBinding(
            binding_id="multi",
            policy=InferencePolicy.LOCAL_ONLY,
            candidate_embedders=[
                CandidateEmbedder(
                    kb_id=kb_a, version_id=version_a,
                    fingerprint=profile_a.fingerprint(), binding=_role(profile_a),
                ),
                CandidateEmbedder(
                    kb_id=kb_b, version_id=version_b,
                    fingerprint=profile_b.fingerprint(), binding=_role(profile_b),
                ),
            ],
        )
        access = AccessScope(principal_id="p", kb_ids=[kb_a, kb_b])

        hits = await retriever.retrieve("安装步骤", scope, binding, 5, access=access)

        assert {hit.kb_id for hit in hits} == {kb_a, kb_b}
        assert {key for key, _ in embedder.calls} == {"a", "b"}
        assert all(hit.score <= 1.0 for hit in hits)
        assert all(isinstance(hit, Hit) for hit in hits)
    finally:
        await store.close()
