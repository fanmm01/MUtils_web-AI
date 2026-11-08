"""A1 snapshot-store integrity edges.

Sealed snapshots are the immutable evidence boundary: a file that changed,
disappeared or escaped its manifest must fail closed instead of returning a
different revision under the same citation identity.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qa_contracts.errors import Conflict, NotFound, ResourceGone
from qa_contracts.knowledge import Chunk, Locator, Revision, utc_now
from qa_infrastructure.snapshots import (
    MANIFEST_FILE,
    FileSnapshotStore,
    SnapshotCitationMetadataWriter,
)


async def _sealed(root: Path, kb_id: str = "kb1", version_id: str = "v1") -> FileSnapshotStore:
    files = FileSnapshotStore(root)
    handle = await files.stage(["doc1"], kb_id=kb_id, version_id=version_id)
    await files.append_chunks(
        handle,
        [
            Chunk(
                chunk_id="chunk1",
                kb_id=kb_id,
                version_id=version_id,
                revision_id="rev1",
                content_hash="h1",
                text="正文",
                locator=Locator(kind="text_lines", start_line=1, end_line=1),
                ordinal=0,
            )
        ],
    )
    await files.write_revision(
        handle,
        Revision(revision_id="rev1", document_id="doc1", normalized_text="正文"),
    )
    await files.seal(handle, kb_id=kb_id, version_id=version_id)
    return files


async def test_staging_replaces_an_existing_handle_and_seal_conflicts(tmp_path: Path) -> None:
    files = await _sealed(tmp_path)
    handle = await files.stage([], kb_id="kb1", version_id="v1")  # re-staging wipes it
    with pytest.raises(Conflict):
        await files.seal(handle, kb_id="kb1", version_id="v1")


async def test_sealed_sidecar_file_round_trip_and_unsigned_entry(tmp_path: Path) -> None:
    files = await _sealed(tmp_path)
    directory = files.version_dir("kb1", "v1")
    payload = b'{"rev1": {"title": "x"}}'
    (directory / "citation-metadata.json").write_bytes(payload)
    manifest = json.loads((directory / MANIFEST_FILE).read_text(encoding="utf-8"))
    manifest["digests"]["citation-metadata.json"] = __import__("hashlib").sha256(
        payload
    ).hexdigest()
    (directory / MANIFEST_FILE).write_text(json.dumps(manifest), encoding="utf-8")
    assert await files.verify("kb1", "v1") is True
    assert (
        await files.read_sealed_file("kb1", "v1", "citation-metadata.json")
    ) == payload
    # A manifest entry whose file vanished after sealing is a corrupted snapshot.
    (directory / "citation-metadata.json").unlink()
    assert await files.verify("kb1", "v1") is False
    with pytest.raises(ResourceGone):
        await files.read_sealed_file("kb1", "v1", "citation-metadata.json")


async def test_unsafe_ids_and_relative_paths_are_rejected(tmp_path: Path) -> None:
    files = FileSnapshotStore(tmp_path)
    with pytest.raises(ValueError):
        await files.stage([], kb_id="../escape", version_id="v1")
    handle = await files.stage([], kb_id="kb1", version_id="v1")
    for path in ("", "..", "a/../b", "a\\b", "C:/x", MANIFEST_FILE):
        with pytest.raises(ValueError):
            await files.write_sealed_file(handle, path, b"{}")
    await files.seal(handle, kb_id="kb1", version_id="v1")
    for path in ("..", "a\\b", "C:/x"):
        with pytest.raises(ValueError):
            await files.read_sealed_file("kb1", "v1", path)


async def test_missing_directories_files_and_staged_handles_are_not_found(tmp_path: Path) -> None:
    files = FileSnapshotStore(tmp_path)
    with pytest.raises(NotFound):
        await files.append_chunks("missing", [])
    with pytest.raises(NotFound):
        await files.write_revision("missing", Revision(revision_id="r", document_id="d"))
    with pytest.raises(NotFound):
        await files.write_sealed_file("missing", "x", b"{}")
    with pytest.raises(NotFound):
        await files.open("kb1", "missing")
    assert await files.verify("kb1", "missing") is False
    await files.discard("missing")


async def test_verify_rejects_tampering_extra_files_and_nonobject_manifests(tmp_path: Path) -> None:
    files = await _sealed(tmp_path)
    directory = files.version_dir("kb1", "v1")
    assert await files.verify("kb1", "v1") is True

    (directory / "extra.txt").write_text("extra", encoding="utf-8")
    assert await files.verify("kb1", "v1") is False
    (directory / "extra.txt").unlink()

    (directory / "chunks.jsonl").write_text("{}\n", encoding="utf-8")
    assert await files.verify("kb1", "v1") is False

    manifest = json.loads((directory / MANIFEST_FILE).read_text(encoding="utf-8"))
    manifest["kb_id"] = "other"
    (directory / MANIFEST_FILE).write_text(json.dumps(manifest), encoding="utf-8")
    assert await files.verify("kb1", "v1") is False

    (directory / MANIFEST_FILE).write_text("[]", encoding="utf-8")
    assert await files.verify("kb1", "v1") is False

    (directory / MANIFEST_FILE).unlink()
    assert await files.verify("kb1", "v1") is False


async def test_readers_fail_closed_after_the_manifest_loses_a_file(tmp_path: Path) -> None:
    files = await _sealed(tmp_path)
    directory = files.version_dir("kb1", "v1")
    with pytest.raises(NotFound):
        await files.read_sealed_file("kb1", "v1", "missing.json")
    manifest = json.loads((directory / MANIFEST_FILE).read_text(encoding="utf-8"))
    manifest["digests"]["missing.json"] = "0" * 64
    (directory / MANIFEST_FILE).write_text(json.dumps(manifest), encoding="utf-8")
    assert await files.verify("kb1", "v1") is False
    with pytest.raises(ResourceGone):
        await files.load_revision("kb1", "v1", "rev1")
    with pytest.raises(ResourceGone):
        await files.load_chunks("kb1", "v1", ["chunk1"])
    with pytest.raises(ResourceGone):
        await files.load_all_chunks("kb1", "v1")


async def test_chunk_and_revision_readers_reject_wrong_identity(tmp_path: Path) -> None:
    files = await _sealed(tmp_path)
    assert [chunk.chunk_id for chunk in await files.load_chunks("kb1", "v1", ["chunk1"])] == [
        "chunk1"
    ]
    assert await files.load_chunks("kb1", "v1", ["other"]) == []
    # A missing chunk file after sealing is a corrupted snapshot, not empty data.
    directory = files.version_dir("kb1", "v1")
    (directory / "chunks.jsonl").unlink()
    with pytest.raises(ResourceGone):
        await files.load_all_chunks("kb1", "v1")
    assert await files.verify("kb1", "v1") is False

    files = await _sealed(tmp_path / "second", version_id="v2")
    with pytest.raises(NotFound):
        await files.load_revision("kb1", "v2", "missing")


async def test_citation_metadata_writer_rejects_a_mismatched_revision_map(tmp_path: Path) -> None:
    from qa_contracts.knowledge import KnowledgeBase
    from qa_infrastructure.repositories import SQLiteKnowledgeRepository
    from qa_infrastructure.sqlite import SQLiteStore

    database = tmp_path / "var" / "qa.sqlite3"
    await SQLiteStore(database).migrate("head")
    store = SQLiteStore(database)
    await store.open()
    try:
        knowledge = SQLiteKnowledgeRepository(store)
        await knowledge.create(
            KnowledgeBase(kb_id="kb1", name="kb1", etag="e1", updated_at=utc_now())
        )
        writer = SnapshotCitationMetadataWriter(knowledge=knowledge)
        from qa_contracts.answers import CitationMetadata

        metadata = CitationMetadata(
            revision_id="rev1",
            revision_digest="sha256:" + "d" * 64,
            kb_name="kb1",
            document_title="标题",
        )
        payload = json.loads(await writer.build("kb1", {"rev1": metadata}))
        assert payload["rev1"]["document_title"] == "标题"
        with pytest.raises(ResourceGone):
            await writer.build("kb1", {"rev2": metadata})
        with pytest.raises(NotFound):
            await writer.build("missing", {})
    finally:
        await store.close()
