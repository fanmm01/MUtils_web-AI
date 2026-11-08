"""A1 authorized-reader edges over real sealed files and a temporary SQLite store.

The authorization and pinning guards are the evidence boundary: each case below
asserts the read is refused or bound to the pinned scope, never silently served
from the current document or another KB.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qa_contracts.answers import CitationMetadata
from qa_contracts.errors import NotFound, PermissionDenied, ResourceGone
from qa_contracts.knowledge import (
    Chunk,
    KnowledgeBase,
    Locator,
    Revision,
    Snapshot,
    SnapshotState,
    utc_now,
)
from qa_contracts.models import AccessScope
from qa_contracts.selection import KBTarget, PinnedKBTarget, ResolvedScope
from qa_infrastructure.repositories import (
    SQLiteKnowledgeRepository,
    SQLiteSnapshotRepository,
)
from qa_infrastructure.snapshots import (
    CITATION_METADATA_FILE,
    PublishedRevisionEvidenceReader,
    PublishedSnapshotReader,
    SnapshotCitationMetadataWriter,
)
from qa_infrastructure.sqlite import SQLiteStore


async def _reader(tmp_path: Path, *, published: bool = True):
    database = tmp_path / "var" / "qa.sqlite3"
    await SQLiteStore(database).migrate("head")
    store = SQLiteStore(database)
    await store.open()
    knowledge = SQLiteKnowledgeRepository(store)
    snapshots = SQLiteSnapshotRepository(store)
    files = __import__(
        "qa_infrastructure.snapshots", fromlist=["FileSnapshotStore"]
    ).FileSnapshotStore(tmp_path / "var" / "snapshots")
    await knowledge.create(
        KnowledgeBase(
            kb_id="kb1",
            name="kb1",
            etag="e1",
            active_version_id="v1",
            updated_at=utc_now(),
        )
    )
    handle = await files.stage(["doc1"], kb_id="kb1", version_id="v1")
    await files.append_chunks(
        handle,
        [
            Chunk(
                chunk_id="chunk1",
                kb_id="kb1",
                version_id="v1",
                revision_id="rev1",
                content_hash="h1",
                text="正文",
                locator=Locator(kind="text_lines", start_line=1, end_line=1),
                ordinal=0,
            )
        ],
    )
    await files.write_revision(
        handle, Revision(revision_id="rev1", document_id="doc1", normalized_text="正文")
    )
    await files.write_sealed_file(
        handle,
        CITATION_METADATA_FILE,
        await SnapshotCitationMetadataWriter(knowledge=knowledge).build(
            "kb1",
            {
                "rev1": CitationMetadata(
                    revision_id="rev1",
                    revision_digest=Revision(
                        revision_id="rev1", document_id="doc1", normalized_text="正文"
                    ).digest(),
                    kb_name="kb1",
                    document_title="文档",
                )
            },
        ),
    )
    await files.seal(handle, kb_id="kb1", version_id="v1")
    await snapshots.save(
        Snapshot(
            version_id="v1",
            kb_id="kb1",
            state=SnapshotState.PUBLISHED if published else SnapshotState.READY,
            keyword_profile="zh",
            keyword_index_ref="ref",
            document_revisions={"doc1": "rev1"},
            indexed_file_ids=["doc1"],
        )
    )
    from qa_infrastructure.repositories import SQLiteContentRepository

    await SQLiteContentRepository(store).append_revision(
        "doc1",
        Revision(revision_id="rev1", document_id="doc1", normalized_text="正文"),
        None,
        kb_id="kb1",
        title="文档",
    )
    reader = PublishedSnapshotReader(
        store=store, files=files, knowledge=knowledge, snapshots=snapshots
    )
    return store, reader, files


def test_resolve_many_rejects_empty_and_duplicate_targets(tmp_path: Path) -> None:
    import asyncio

    async def run() -> None:
        store, reader, _files = await _reader(tmp_path)
        access = AccessScope(principal_id="p", kb_ids=["kb1"])
        with pytest.raises(ValueError, match="at least one"):
            await reader.resolve_many([], access)
        with pytest.raises(ValueError, match="only once"):
            await reader.resolve_many(
                [
                    KBTarget(kb_id="kb1", version_id="v1"),
                    KBTarget(kb_id="kb1", version_id="v1"),
                ],
                access,
            )
        await store.close()

    asyncio.run(run())


def test_ready_snapshot_is_not_readable_and_cross_kb_version_is_hidden(tmp_path: Path) -> None:
    import asyncio

    async def run() -> None:
        store, reader, _files = await _reader(tmp_path, published=False)
        access = AccessScope(principal_id="p", kb_ids=["kb1"])
        with pytest.raises(NotFound, match="published version"):
            await reader.resolve("kb1", "v1", access)
        with pytest.raises(NotFound, match="revision"):
            await reader.load_revision("missing", access)
        await store.close()

    asyncio.run(run())


def test_reader_refuses_a_kb_outside_the_access_scope(tmp_path: Path) -> None:
    import asyncio

    async def run() -> None:
        store, reader, _files = await _reader(tmp_path)
        with pytest.raises(PermissionDenied):
            await reader.resolve("kb1", None, AccessScope(principal_id="p", kb_ids=[]))
        with pytest.raises(PermissionDenied):
            await reader.search_scope(
                PinnedKBTarget(kb_id="kb1", version_id="v1"),
                AccessScope(principal_id="p", kb_ids=[]),
            )
        await store.close()

    asyncio.run(run())


def test_evidence_reader_rejects_bad_scopes_and_wrong_revisions(tmp_path: Path) -> None:
    import asyncio

    async def run() -> None:
        store, reader, _files = await _reader(tmp_path)
        evidence = PublishedRevisionEvidenceReader(reader)
        access = AccessScope(principal_id="p", kb_ids=["kb1"])
        scope = ResolvedScope(
            scope_id="s", targets=[PinnedKBTarget(kb_id="kb1", version_id="v1")]
        )
        with pytest.raises(NotFound):
            await evidence.load_chunks([], scope, access)
        with pytest.raises(PermissionDenied):
            await evidence.load_chunks(
                ["chunk1"], scope, AccessScope(principal_id="p", kb_ids=[])
            )
        with pytest.raises(PermissionDenied):
            await evidence.load_revision(
                "rev1", scope, AccessScope(principal_id="p", kb_ids=[])
            )
        # A revision belonging to no pinned KB is refused, not looked up anyway.
        other = ResolvedScope(
            scope_id="s", targets=[PinnedKBTarget(kb_id="other", version_id="v1")]
        )
        with pytest.raises(PermissionDenied):
            await evidence.load_revision("rev1", other, access)
        # A revision that exists but is not part of the pinned snapshot is gone.
        from qa_contracts.errors import ResourceGone as Gone

        await store.execute(
            "INSERT INTO documents (document_id, kb_id, title, latest_revision_id,"
            " content_kind, updated_at) VALUES ('doc2', 'kb1', 'x', 'rev2', 'document', ?)",
            (utc_now().isoformat(),),
        )
        await store.execute(
            "INSERT INTO revisions (revision_id, document_id, source_id, normalized_text,"
            " created_at) VALUES ('rev2', 'doc2', NULL, 'x', ?)",
            (utc_now().isoformat(),),
        )
        with pytest.raises(Gone, match="not in the pinned snapshot"):
            await evidence.load_revision("rev2", scope, access)
        await store.close()

    asyncio.run(run())


def test_citation_metadata_is_read_from_the_pinned_snapshot_only(tmp_path: Path) -> None:
    import asyncio

    async def run() -> None:
        store, reader, files = await _reader(tmp_path)
        evidence = PublishedRevisionEvidenceReader(reader)
        access = AccessScope(principal_id="p", kb_ids=["kb1"])
        scope = ResolvedScope(
            scope_id="s", targets=[PinnedKBTarget(kb_id="kb1", version_id="v1")]
        )
        metadata = await evidence.load_citation_metadata("rev1", scope, access)
        assert metadata.document_title == "文档"
        path = files.version_dir("kb1", "v1") / CITATION_METADATA_FILE
        original = path.read_bytes()
        path.write_text(json.dumps({"rev1": {"revision_id": "rev1"}}), encoding="utf-8")
        with pytest.raises(ResourceGone):
            await evidence.load_citation_metadata("rev1", scope, access)
        path.write_bytes(original)
        payload = json.loads(original)
        payload["rev1"]["revision_digest"] = "sha256:" + "b" * 64
        path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(ResourceGone):
            await evidence.load_citation_metadata("rev1", scope, access)
        await store.close()

    asyncio.run(run())
