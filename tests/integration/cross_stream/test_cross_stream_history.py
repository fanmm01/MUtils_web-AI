"""Historical citations stay pinned after a newer snapshot is published."""

from __future__ import annotations

from pathlib import Path

import pytest

from kb_management.chunking import Chunker
from kb_management.content import ContentService
from kb_management.indexing import BuildRequest, IndexBuilder, SnapshotPublisher
from kb_management.parsers import ParserRegistry
from kb_management.service import KBService
from qa_assistant.evidence import EvidenceGuard
from qa_assistant.retrieval import FederatedRetriever, HybridRetriever
from qa_contracts.answers import Citation
from qa_contracts.knowledge import ChunkProfile, CreateKB, PutDocument
from qa_contracts.models import InferenceBinding, InferencePolicy
from qa_contracts.operations import AccessScope
from qa_contracts.selection import PinnedKBTarget, ResolvedScope
from qa_infrastructure.indexes import BM25Index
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


@pytest.mark.asyncio
async def test_citation_detail_stays_on_old_revision_after_new_publish(tmp_path: Path) -> None:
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
            CreateKB(name="历史库", description="历史引用")
        )
        receipt = await ContentService(content=content, qa_pairs=None).put(
            PutDocument(kb_id=kb.kb_id, title="旧标题", text="旧版本的引用文本。")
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
        first = await builder.build(BuildRequest(kb_id=kb.kb_id))
        assert first.failed is False, first.reason
        await SnapshotPublisher(
            knowledge=knowledge, snapshots=snapshots, files=files
        ).publish(first.snapshot.version_id, None)
        reader = PublishedSnapshotReader(
            store=store, files=files, knowledge=knowledge, snapshots=snapshots
        )
        evidence = PublishedRevisionEvidenceReader(reader)
        old_scope = ResolvedScope(
            scope_id="old-scope",
            targets=[PinnedKBTarget(kb_id=kb.kb_id, version_id=first.snapshot.version_id)],
        )
        access = AccessScope(principal_id="p", kb_ids=[kb.kb_id])
        hits = await FederatedRetriever(
            retriever=HybridRetriever(
                keyword_reader=BM25Index(index_root), evidence_reader=evidence
            ),
            snapshots=reader,
        ).retrieve(
            "旧版本",
            old_scope,
            InferenceBinding(binding_id="b", policy=InferencePolicy.LOCAL_ONLY),
            5,
            access=access,
        )
        assert hits
        hit = hits[0]
        old_revision = await evidence.load_revision(hit.revision_id, old_scope, access)
        old_metadata = await evidence.load_citation_metadata(
            hit.revision_id, old_scope, access
        )
        citation = Citation(
            citation_id=hit.chunk_id,
            chunk_id=hit.chunk_id,
            kb_id=hit.kb_id,
            version_id=hit.version_id,
            revision_id=hit.revision_id,
            revision_digest=old_revision.digest(),
            quote=hit.text,
            locator=hit.locator,
            content_hash=hit.content_hash,
            detail_path=f"/v1/answers/a/citations/{hit.chunk_id}",
        )

        old_document_revision = await content.latest_revision(receipt.document_id)
        await ContentService(content=content, qa_pairs=None).put(
            PutDocument(
                kb_id=kb.kb_id,
                title="新标题",
                text="新版本完全不同的事实。",
                expected_revision_id=old_document_revision.revision_id,
            ),
            document_id=receipt.document_id,
        )
        second = await builder.build(BuildRequest(kb_id=kb.kb_id))
        assert second.failed is False, second.reason
        await SnapshotPublisher(
            knowledge=knowledge, snapshots=snapshots, files=files
        ).publish(second.snapshot.version_id, first.snapshot.version_id)

        old_detail = await EvidenceGuard(
            snapshots=evidence, support_checker=object()
        ).resolve(citation, old_scope, access)

        assert old_detail.citation == citation
        assert old_detail.document_title == "旧标题"
        assert old_metadata.revision_digest == old_revision.digest()
        assert old_detail.citation.version_id == first.snapshot.version_id
    finally:
        await store.close()
