"""Immutable snapshot files and the authorized published-snapshot reader.

A snapshot directory is built under ``staging/`` and renamed into
``<kb_id>/<version_id>/`` only after every file is written and verified. Old
versions are never overwritten: a rollback simply points at an existing
directory. Publishing to the active pointer is the database's job; this module
only guarantees that the files behind a ready version are complete.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
from pathlib import Path

from qa_contracts.answers import CitationMetadata, Hit
from qa_contracts.base import ID
from qa_contracts.errors import Conflict, NotFound, ResourceGone
from qa_contracts.knowledge import Chunk, Revision, SearchScope, Snapshot, SnapshotState
from qa_contracts.operations import AccessScope
from qa_contracts.selection import KBTarget, PinnedKBTarget, ResolvedScope

from .repositories import SQLiteKnowledgeRepository, SQLiteSnapshotRepository
from .sqlite import SQLiteStore

CHUNKS_FILE = "chunks.jsonl"
MANIFEST_FILE = "snapshot.json"
REVISION_DIR = "revisions"
CITATION_METADATA_FILE = "citation-metadata.json"


class FileSnapshotStore:
    """Stages a complete directory, then seals it with a manifest digest."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    # -- staging ----------------------------------------------------------
    async def stage(
        self, manifest: list[str], *, kb_id: ID, version_id: ID
    ) -> ID:
        return await asyncio.to_thread(self._stage_sync, manifest, kb_id, version_id)

    def _stage_sync(self, manifest: list[str], kb_id: ID, version_id: ID) -> ID:
        handle = f"{_safe(kb_id)}--{_safe(version_id)}"
        staging_root = self.root / "staging"
        staging = staging_root / _safe(handle)
        if _has_link_component(self.root, staging):
            raise ValueError("staging directory must not traverse a symlink or junction")
        _ensure_within(staging, staging_root)
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        chunks_file = staging / CHUNKS_FILE
        manifest_file = staging / MANIFEST_FILE
        if _has_link_component(staging, chunks_file) or _has_link_component(
            staging, manifest_file
        ):
            raise ValueError("staging file must not be a symlink or junction")
        _ensure_within(chunks_file, staging)
        _ensure_within(manifest_file, staging)
        chunks_file.write_text("", encoding="utf-8")
        manifest_file.write_text(
            json.dumps({"files": sorted(manifest)}, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
        return handle

    async def append_chunks(self, handle: ID, chunks: list[Chunk]) -> None:
        await asyncio.to_thread(self._append_chunks_sync, handle, chunks)

    def _append_chunks_sync(self, handle: ID, chunks: list[Chunk]) -> None:
        staging = self._staging(handle)
        chunks_file = staging / CHUNKS_FILE
        _ensure_within(chunks_file, staging)
        if _is_link(chunks_file):
            raise ValueError("chunk file must not be a symlink or junction")
        with chunks_file.open("a", encoding="utf-8") as stream:
            for chunk in chunks:
                stream.write(chunk.model_dump_json() + "\n")

    async def write_revision(self, handle: ID, revision: Revision) -> None:
        await asyncio.to_thread(self._write_revision_sync, handle, revision)

    async def write_sealed_file(
        self, handle: ID, relative_path: str, payload: bytes
    ) -> None:
        parts = relative_path.split("/")
        if (
            not parts
            or any(part in {"", ".", ".."} for part in parts)
            or "\\" in relative_path
            or ":" in relative_path
            or any(ord(ch) < 32 for ch in relative_path)
            or relative_path == MANIFEST_FILE
        ):
            raise ValueError("sealed file path must be a safe relative path")
        await asyncio.to_thread(self._write_sealed_file_sync, handle, parts, payload)

    def _write_sealed_file_sync(self, handle: ID, parts: list[str], payload: bytes) -> None:
        staging = self._staging(handle)
        current = staging
        for part in parts:
            current = current / part
            if _is_link(current):
                raise ValueError("sealed file path must not traverse a symlink or junction")
        target = staging.joinpath(*parts)
        _ensure_within(target, staging)
        target.parent.mkdir(parents=True, exist_ok=True)
        _ensure_within(target, staging)
        if _is_link(target):
            raise ValueError("sealed file must not be a symlink or junction")
        target.write_bytes(payload)

    async def read_sealed_file(
        self, kb_id: ID, version_id: ID, relative_path: str
    ) -> bytes:
        parts = relative_path.split("/")
        if (
            not parts
            or any(part in {"", ".", ".."} for part in parts)
            or "\\" in relative_path
            or ":" in relative_path
            or any(ord(ch) < 32 for ch in relative_path)
        ):
            raise ValueError("sealed file path must be a safe relative path")
        if not await self.verify(kb_id, version_id):
            raise ResourceGone("snapshot files")
        directory = self.version_dir(kb_id, version_id)
        manifest = json.loads((directory / MANIFEST_FILE).read_text(encoding="utf-8"))
        if relative_path not in manifest.get("digests", {}):
            raise NotFound("sealed snapshot file")
        path = directory.joinpath(*parts)
        if _has_link_component(directory, path):
            raise ResourceGone("snapshot files")
        _ensure_within(path, directory)
        try:
            return await asyncio.to_thread(path.read_bytes)
        except FileNotFoundError as exc:
            raise NotFound("sealed snapshot file") from exc

    def _write_revision_sync(self, handle: ID, revision: Revision) -> None:
        staging = self._staging(handle)
        target = staging / REVISION_DIR
        _ensure_within(target, staging)
        if _is_link(target):
            raise ValueError("revision directory must not be a symlink or junction")
        target.mkdir(parents=True, exist_ok=True)
        revision_file = target / f"{_safe(revision.revision_id)}.json"
        _ensure_within(revision_file, target)
        if _is_link(revision_file):
            raise ValueError("revision file must not be a symlink or junction")
        revision_file.write_text(
            revision.model_dump_json(), encoding="utf-8"
        )

    async def seal(self, handle: ID, *, kb_id: ID, version_id: ID) -> ID:
        return await asyncio.to_thread(self._seal_sync, handle, kb_id, version_id)

    def _seal_sync(self, handle: ID, kb_id: ID, version_id: ID) -> ID:
        staging = self._staging(handle)
        manifest_path = staging / MANIFEST_FILE
        _ensure_within(manifest_path, staging)
        if _is_link(manifest_path) or not manifest_path.is_file():
            raise ValueError("staging manifest is invalid")
        digests = {
            path.relative_to(staging).as_posix(): _digest(path)
            for path in _iter_snapshot_files(staging)
            if path != manifest_path
        }
        sealed = dict(json.loads(manifest_path.read_text(encoding="utf-8")))
        sealed["kb_id"] = kb_id
        sealed["version_id"] = version_id
        sealed["digests"] = digests
        manifest_path.write_text(
            json.dumps(sealed, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        final = self.version_dir(kb_id, version_id)
        if final.exists():
            raise Conflict(f"new version {version_id}", f"existing {version_id}")
        final.parent.mkdir(parents=True, exist_ok=True)
        if _has_link_component(self.root, final):
            raise ValueError("version directory must not traverse a symlink or junction")
        _ensure_within(final, self.root / "versions")
        os.replace(staging, final)
        return version_id

    async def discard(self, handle: ID) -> None:
        await asyncio.to_thread(self._discard_sync, handle)

    def _discard_sync(self, handle: ID) -> None:
        staging_root = self.root / "staging"
        staging = staging_root / _safe(handle)
        if _has_link_component(self.root, staging):
            raise ValueError("staging directory must not traverse a symlink or junction")
        _ensure_within(staging, staging_root)
        if staging.exists():
            shutil.rmtree(staging)

    # -- reading ----------------------------------------------------------
    def version_dir(self, kb_id: ID, version_id: ID) -> Path:
        versions_root = self.root / "versions"
        target = versions_root / _safe(kb_id) / _safe(version_id)
        if _has_link_component(self.root, target):
            raise ValueError("version directory must not traverse a symlink or junction")
        _ensure_within(target, versions_root)
        return target

    async def open(self, kb_id: ID, version_id: ID) -> Path:
        path = self.version_dir(kb_id, version_id)
        if _has_link_component(self.root, path):
            raise ValueError("version directory must not traverse a symlink or junction")
        if not path.is_dir():
            raise NotFound("version files")
        return path

    async def verify(self, kb_id: ID, version_id: ID) -> bool:
        safe_kb = _safe(kb_id)
        safe_version = _safe(version_id)
        try:
            path = self.version_dir(safe_kb, safe_version)
        except ValueError:
            return False
        if not path.is_dir():
            return False
        return await asyncio.to_thread(_verify_dir, path, kb_id, version_id)

    async def load_chunks(self, kb_id: ID, version_id: ID, ids: list[ID]) -> list[Chunk]:
        return await asyncio.to_thread(self._load_chunks_sync, kb_id, version_id, set(ids))

    def _load_chunks_sync(self, kb_id: ID, version_id: ID, wanted: set[str]) -> list[Chunk]:
        safe_kb = _safe(kb_id)
        safe_version = _safe(version_id)
        try:
            directory = self.version_dir(safe_kb, safe_version)
        except ValueError as exc:
            raise ResourceGone("snapshot files") from exc
        if not _verify_dir(directory, kb_id, version_id):
            raise ResourceGone("snapshot files")
        path = directory / CHUNKS_FILE
        if not path.is_file():
            raise NotFound("chunk file")
        found: list[Chunk] = []
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                chunk = Chunk.model_validate_json(line)
                if chunk.chunk_id in wanted and (chunk.kb_id, chunk.version_id) == (
                    kb_id,
                    version_id,
                ):
                    found.append(chunk)
        return found

    async def load_all_chunks(self, kb_id: ID, version_id: ID) -> list[Chunk]:
        return await asyncio.to_thread(self._load_all_sync, kb_id, version_id)

    def _load_all_sync(self, kb_id: ID, version_id: ID) -> list[Chunk]:
        safe_kb = _safe(kb_id)
        safe_version = _safe(version_id)
        try:
            directory = self.version_dir(safe_kb, safe_version)
        except ValueError as exc:
            raise ResourceGone("snapshot files") from exc
        if not _verify_dir(directory, kb_id, version_id):
            raise ResourceGone("snapshot files")
        path = directory / CHUNKS_FILE
        if not path.is_file():
            raise NotFound("chunk file")
        chunks = [
            Chunk.model_validate_json(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if any((chunk.kb_id, chunk.version_id) != (kb_id, version_id) for chunk in chunks):
            raise ValueError("chunk file contains chunks from another snapshot")
        return chunks

    async def load_revision(self, kb_id: ID, version_id: ID, revision_id: ID) -> Revision:
        return await asyncio.to_thread(
            self._load_revision_sync, kb_id, version_id, revision_id
        )

    def _load_revision_sync(self, kb_id: ID, version_id: ID, revision_id: ID) -> Revision:
        safe_kb = _safe(kb_id)
        safe_version = _safe(version_id)
        safe_revision = _safe(revision_id)
        try:
            directory = self.version_dir(safe_kb, safe_version)
        except ValueError as exc:
            raise ResourceGone("snapshot files") from exc
        if not _verify_dir(directory, kb_id, version_id):
            raise ResourceGone("snapshot files")
        revision_dir = directory / REVISION_DIR
        path = revision_dir / f"{safe_revision}.json"
        if _has_link_component(directory, path):
            raise ResourceGone("snapshot files")
        _ensure_within(path, revision_dir)
        if not path.is_file():
            raise NotFound("revision")
        revision = Revision.model_validate_json(path.read_text(encoding="utf-8"))
        if revision.revision_id != revision_id:
            raise ResourceGone("revision files")
        return revision

    def _staging(self, handle: ID) -> Path:
        staging_root = self.root / "staging"
        path = staging_root / _safe(handle)
        if _has_link_component(self.root, path):
            raise ValueError("staging directory must not traverse a symlink or junction")
        _ensure_within(path, staging_root)
        if not path.is_dir():
            raise NotFound("staging handle")
        return path


class SnapshotCitationMetadataWriter:
    """Build the sealed historical citation-label sidecar for one KB snapshot."""

    def __init__(self, *, knowledge: SQLiteKnowledgeRepository) -> None:
        self._knowledge = knowledge

    async def build(self, kb_id: ID, labels: dict[str, CitationMetadata]) -> bytes:
        await self._knowledge.get(kb_id)
        entries = {
            revision_id: metadata.model_dump(mode="json")
            for revision_id, metadata in sorted(labels.items())
            if metadata.revision_id == revision_id
        }
        if set(entries) != set(labels):
            raise ResourceGone("citation metadata revision map")
        return json.dumps(
            entries, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")


class PublishedSnapshotReader:
    """The authorized read port A2 consumes; resolves each request once."""

    def __init__(
        self,
        *,
        store: SQLiteStore | None = None,
        files: FileSnapshotStore | None = None,
        knowledge: SQLiteKnowledgeRepository | None = None,
        snapshots: SQLiteSnapshotRepository | None = None,
    ) -> None:
        self._store = store
        self._files = files
        self._knowledge = knowledge or (
            SQLiteKnowledgeRepository(store) if store is not None else None
        )
        self._snapshots = snapshots or (
            SQLiteSnapshotRepository(store) if store is not None else None
        )

    async def resolve(self, kb_id: ID, version_id: ID | None, access: AccessScope) -> Snapshot:
        self._require_wired()
        self._authorize(kb_id, access)
        snapshot = await self._pin(kb_id, version_id)
        await self._require_files(snapshot)
        return snapshot

    async def load_document_revision_chunks(
        self, revision_id: ID, access: AccessScope
    ) -> tuple[Revision, list[Chunk]]:
        """Read one explicit content revision and its chunks, if published.

        This is the content-management reader for a document list entry. It
        accepts an exact revision that belongs to a published snapshot; it never
        resolves ``latest`` and never reads the current source file. An
        unpublished revision (only stored in the database, not in a sealed
        snapshot) is returned without chunks so the caller can still render its
        deterministic normalized text.
        """
        self._require_wired()
        row = await self._store.fetchone(
            "SELECT documents.kb_id, revisions.document_id FROM revisions"
            " JOIN documents ON revisions.document_id = documents.document_id"
            " WHERE revisions.revision_id = ?",
            (revision_id,),
        )
        if row is None:
            raise NotFound("revision")
        kb_id = row["kb_id"]
        document_id = row["document_id"]
        self._authorize(kb_id, access)
        for snapshot in await self._snapshots.list(kb_id):
            if snapshot.state != SnapshotState.PUBLISHED:
                continue
            if snapshot.document_revisions.get(document_id) != revision_id:
                continue
            await self._require_files(snapshot)
            try:
                revision = await self._files.load_revision(
                    kb_id, snapshot.version_id, revision_id
                )
                all_chunks = await self._files.load_all_chunks(
                    kb_id, snapshot.version_id
                )
                return revision, [
                    chunk for chunk in all_chunks if chunk.revision_id == revision_id
                ]
            except NotFound:
                continue
        # No sealed published snapshot owns this exact revision. The SQLite
        # revision is the same immutable payload; content management already
        # exposes it through GET /v1/documents, so returning it here does not
        # widen authorization. It carries no chunks, hence no precise location.
        revision_row = await self._store.fetchone(
            "SELECT * FROM revisions WHERE revision_id = ? AND document_id = ?",
            (revision_id, document_id),
        )
        if revision_row is None:
            raise NotFound("revision")
        from .repositories import _revision as _revision_from_row

        return _revision_from_row(revision_row), []

    async def resolve_many(
        self, targets: list[KBTarget], access: AccessScope
    ) -> ResolvedScope:
        self._require_wired()
        if not targets:
            raise ValueError("at least one target is required")
        if len({target.kb_id for target in targets}) != len(targets):
            raise ValueError("a knowledge base may appear only once")
        scope_id = "scope_" + hashlib.sha256(
            "\0".join(f"{t.kb_id}:{t.version_id or ''}" for t in targets).encode("utf-8")
        ).hexdigest()[:24]
        pinned: list[PinnedKBTarget] = []
        # One read transaction keeps every version pin in a single consistent row set.
        async with self._store.transaction():
            for target in targets:
                self._authorize(target.kb_id, access)
                snapshot = await self._pin(target.kb_id, target.version_id)
                await self._require_files(snapshot)
                pinned.append(
                    PinnedKBTarget(kb_id=snapshot.kb_id, version_id=snapshot.version_id)
                )
        return ResolvedScope(scope_id=scope_id, targets=pinned)

    async def search_scope(self, target: PinnedKBTarget, access: AccessScope) -> SearchScope:
        self._require_wired()
        self._authorize(target.kb_id, access)
        snapshot = await self._pin(target.kb_id, target.version_id)
        await self._require_files(snapshot)
        assert snapshot.keyword_profile and snapshot.keyword_index_ref
        return SearchScope(
            kb_id=snapshot.kb_id,
            version_id=snapshot.version_id,
            scope_id=target.kb_id,
            keyword_profile=snapshot.keyword_profile,
            index_ref=snapshot.keyword_index_ref,
            embedding_profile=snapshot.embedding_profile,
            vector_index_ref=snapshot.vector_index_ref,
            embedding_fingerprint=snapshot.embedding_fingerprint,
        )

    async def load_chunks(
        self, target: PinnedKBTarget, ids: list[ID], access: AccessScope
    ) -> list[Chunk]:
        self._require_wired()
        self._authorize(target.kb_id, access)
        snapshot = await self._pin(target.kb_id, target.version_id)
        await self._require_files(snapshot)
        return await self._files.load_chunks(target.kb_id, target.version_id, ids)

    async def load_revision(self, revision_id: ID, access: AccessScope) -> Revision:
        self._require_wired()
        row = await self._store.fetchone(
            "SELECT documents.kb_id, revisions.document_id FROM revisions"
            " JOIN documents ON revisions.document_id = documents.document_id"
            " WHERE revisions.revision_id = ?",
            (revision_id,),
        )
        if row is None:
            raise NotFound("revision")
        kb_id = row["kb_id"]
        document_id = row["document_id"]
        self._authorize(kb_id, access)
        # A citation must be read from the immutable snapshot that contains that
        # revision, never from the current document body.
        for snapshot in await self._snapshots.list(kb_id):
            if snapshot.state != SnapshotState.PUBLISHED:
                continue
            if snapshot.document_revisions.get(document_id) != revision_id:
                continue
            await self._require_files(snapshot)
            try:
                return await self._files.load_revision(
                    kb_id, snapshot.version_id, revision_id
                )
            except NotFound:
                continue
        raise ResourceGone("revision files")

    # -- helpers ----------------------------------------------------------
    def _require_wired(self) -> None:
        if self._store is None or self._files is None or self._knowledge is None:
            from qa_contracts.errors import FeatureNotImplemented

            raise FeatureNotImplemented("infrastructure.snapshots.reader")

    @staticmethod
    def _authorize(kb_id: ID, access: AccessScope) -> None:
        if not isinstance(access, AccessScope) or kb_id not in access.kb_ids:
            # Unknown and forbidden look identical: no metadata leak.
            from qa_contracts.errors import PermissionDenied

            raise PermissionDenied("retrieve knowledge base")

    async def _pin(self, kb_id: ID, version_id: ID | None) -> Snapshot:
        if version_id is None:
            kb = await self._knowledge.get(kb_id)
            if not kb.active_version_id:
                raise NotFound("published version")
            version_id = kb.active_version_id
        snapshot = await self._snapshots.get(version_id)
        if snapshot.kb_id != kb_id:
            raise NotFound("version")
        return snapshot

    async def _require_files(self, snapshot: Snapshot) -> None:
        if snapshot.state != SnapshotState.PUBLISHED:
            raise NotFound("published version")
        if not await self._files.verify(snapshot.kb_id, snapshot.version_id):
            raise ResourceGone("snapshot files")


class PublishedRevisionEvidenceReader:
    """RevisionEvidenceReader adapter over immutable published snapshots."""

    def __init__(self, snapshots: PublishedSnapshotReader) -> None:
        self._snapshots = snapshots

    async def load_markdown_neighbors(
        self, anchors: list[Hit], scope: ResolvedScope, access: AccessScope
    ) -> dict[ID, list[Chunk]]:
        groups: dict[tuple[ID, ID], list[Hit]] = {}
        for hit in anchors[:3]:
            locator = hit.locator
            if locator and locator.kind == "markdown_lines" and locator.heading:
                groups.setdefault((hit.kb_id, hit.version_id), []).append(hit)
        targets = {(target.kb_id, target.version_id) for target in scope.targets}
        result: dict[ID, list[Chunk]] = {}
        for (kb_id, version_id), hits in groups.items():
            if (kb_id, version_id) not in targets:
                raise ResourceGone("evidence anchor outside the pinned snapshot")
            await self._snapshots.resolve(kb_id, version_id, access)
            rows = await self._snapshots._files.load_all_chunks(kb_id, version_id)
            wanted = {hit.revision_id for hit in hits}
            by_revision: dict[ID, list[Chunk]] = {revision: [] for revision in wanted}
            for row in rows:
                if row.revision_id in wanted:
                    by_revision[row.revision_id].append(row)
            for revision_rows in by_revision.values():
                revision_rows.sort(key=lambda row: row.ordinal)
            for hit in hits:
                chunks = by_revision[hit.revision_id]
                index = next(
                    (idx for idx, chunk in enumerate(chunks) if chunk.chunk_id == hit.chunk_id),
                    None,
                )
                if index is None:
                    raise ResourceGone("pinned evidence anchor")
                anchor = chunks[index]
                neighbors = []
                for candidate in chunks[index + 1 : index + 3]:
                    if (
                        candidate.locator.kind != "markdown_lines"
                        or candidate.locator.heading != anchor.locator.heading
                        or _markdown_heading(candidate)
                    ):
                        break
                    neighbors.append(candidate)
                if (
                    len(neighbors) < 2
                    and index
                    and not _markdown_heading(anchor)
                    and chunks[index - 1].locator.kind == "markdown_lines"
                    and chunks[index - 1].locator.heading == anchor.locator.heading
                ):
                    neighbors.insert(0, chunks[index - 1])
                result[hit.chunk_id] = neighbors
        return result

    async def load_chunks(
        self, chunk_ids: list[ID], scope: ResolvedScope, access: AccessScope
    ) -> list[Chunk]:
        if not isinstance(scope, ResolvedScope) or not chunk_ids:
            raise NotFound("pinned evidence chunks")
        if len({target.kb_id for target in scope.targets}) != len(scope.targets):
            raise ValueError("evidence scope contains duplicate knowledge bases")
        chunks: list[Chunk] = []
        seen: set[tuple[str, str, str]] = set()
        for target in scope.targets:
            if target.kb_id not in access.kb_ids:
                from qa_contracts.errors import PermissionDenied

                raise PermissionDenied("read retrieval evidence")
            await self._snapshots.resolve(target.kb_id, target.version_id, access)
            rows = await self._snapshots._files.load_chunks(
                target.kb_id, target.version_id, chunk_ids
            )
            for chunk in rows:
                key = (chunk.kb_id, chunk.version_id, chunk.chunk_id)
                if key in seen:
                    raise ResourceGone("duplicate pinned evidence chunks")
                if (chunk.kb_id, chunk.version_id) != (
                    target.kb_id,
                    target.version_id,
                ):
                    raise ResourceGone("pinned evidence chunks")
                seen.add(key)
                chunks.append(chunk)
        return chunks

    async def _revision_row(self, revision_id: ID):
        reader = self._snapshots
        reader._require_wired()
        row = await reader._store.fetchone(
            "SELECT documents.kb_id, revisions.document_id FROM revisions"
            " JOIN documents ON revisions.document_id = documents.document_id"
            " WHERE revisions.revision_id = ?",
            (revision_id,),
        )
        if row is None:
            raise NotFound("revision")
        return row

    async def _load_revision(
        self, revision_id: ID, scope: ResolvedScope, access: AccessScope
    ) -> tuple[Revision, Snapshot]:
        row = await self._revision_row(revision_id)
        target = next((item for item in scope.targets if item.kb_id == row["kb_id"]), None)
        if target is None:
            from qa_contracts.errors import PermissionDenied

            raise PermissionDenied("read pinned revision")
        if target.kb_id not in access.kb_ids:
            from qa_contracts.errors import PermissionDenied

            raise PermissionDenied("read pinned revision")
        snapshot = await self._snapshots.resolve(target.kb_id, target.version_id, access)
        if snapshot.document_revisions.get(row["document_id"]) != revision_id:
            raise ResourceGone("revision is not in the pinned snapshot")
        revision = await self._snapshots._files.load_revision(
            target.kb_id, target.version_id, revision_id
        )
        return revision, snapshot

    async def load_revision(
        self, revision_id: ID, scope: ResolvedScope, access: AccessScope
    ) -> Revision:
        revision, _ = await self._load_revision(revision_id, scope, access)
        return revision

    async def load_citation_metadata(
        self, revision_id: ID, scope: ResolvedScope, access: AccessScope
    ) -> CitationMetadata:
        revision, _ = await self._load_revision(revision_id, scope, access)
        row = await self._revision_row(revision_id)
        target = next(item for item in scope.targets if item.kb_id == row["kb_id"])
        raw = await self._snapshots._files.read_sealed_file(
            target.kb_id, target.version_id, CITATION_METADATA_FILE
        )
        entries = json.loads(raw.decode("utf-8"))
        value = entries.get(revision_id) if isinstance(entries, dict) else None
        if not isinstance(value, dict):
            raise ResourceGone("historical citation metadata")
        metadata = CitationMetadata.model_validate(value)
        if metadata.revision_id != revision_id or metadata.revision_digest != revision.digest():
            raise ResourceGone("historical citation metadata")
        return metadata

    async def load_reading(
        self, revision_id: ID, scope: ResolvedScope, access: AccessScope
    ):
        """Read the pinned revision plus every chunk of it in that snapshot.

        The projection is derived from this frozen revision text. The current
        source file and the current document body are never consulted.
        """
        from kb_management.reading import (
            build_projection,
            build_projection_from_text,
            projection_format,
        )

        revision, snapshot = await self._load_revision(revision_id, scope, access)
        chunks = await self._snapshots._files.load_all_chunks(
            snapshot.kb_id, snapshot.version_id
        )
        own = [chunk for chunk in chunks if chunk.revision_id == revision_id]
        reading = await self._sealed_reading(snapshot, revision)
        if reading is not None:
            text, reading_format = reading
            return revision, build_projection_from_text(
                revision,
                own,
                text=text,
                reading_format=reading_format or projection_format(revision),
            )
        return revision, build_projection(revision, own)

    async def load_document_chunks(
        self, revision: Revision, kb_id: ID, access: AccessScope,
    ) -> tuple[list[Chunk], tuple[str, str] | None]:
        self._snapshots._require_wired()
        self._snapshots._authorize(kb_id, access)
        candidates = await self._snapshots._snapshots.list(kb_id)
        for snapshot in candidates:
            if snapshot.document_revisions.get(revision.document_id) != revision.revision_id:
                continue
            if snapshot.state not in {SnapshotState.PUBLISHED, SnapshotState.READY}:
                continue
            if not await self._snapshots._files.verify(kb_id, snapshot.version_id):
                continue
            rows = await self._snapshots._files.load_all_chunks(kb_id, snapshot.version_id)
            return (
                [chunk for chunk in rows if chunk.revision_id == revision.revision_id],
                await self._sealed_reading(snapshot, revision),
            )
        return [], None

    async def _sealed_reading(self, snapshot: object, revision: Revision) -> tuple[str, str] | None:
        reader = getattr(self._snapshots._files, "read_sealed_file", None)
        if reader is None:
            return None
        try:
            raw = await reader(snapshot.kb_id, snapshot.version_id, "reading.json")
            payload = json.loads(raw.decode("utf-8"))
        except (NotFound, ResourceGone, ValueError, OSError):
            return None
        value = payload.get(revision.revision_id) if isinstance(payload, dict) else None
        if not isinstance(value, dict):
            return None
        if value.get("revision_digest") != revision.digest():
            raise ResourceGone("historical reading projection")
        text = value.get("text")
        if not isinstance(text, str):
            raise ResourceGone("historical reading projection")
        return text, str(value.get("reading_format") or "")



def _markdown_heading(chunk: Chunk) -> bool:
    return re.match(r"^ {0,3}#{1,6}\s", chunk.text) is not None


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _has_link_component(root: Path, target: Path) -> bool:
    """Return True if ``root``, ``target``, or any unresolved component between them is a link."""
    if _is_link(root):
        return True
    try:
        rel = target.relative_to(root)
    except ValueError:
        return True
    current = root
    for part in rel.parts:
        if part == "..":
            return True
        current = current / part
        if _is_link(current):
            return True
    return False


def _ensure_within(target: Path, expected_root: Path) -> Path:
    root = expected_root.resolve()
    resolved = target.resolve()
    if not resolved.is_relative_to(root) or resolved == root:
        raise ValueError("path escapes expected snapshot directory")
    return resolved


def _iter_snapshot_files(root: Path) -> list[Path]:
    """Walk ``root`` without following symlinks or Windows NTFS junctions."""
    if _is_link(root) or not root.is_dir():
        raise ValueError("snapshot directory must not be a symlink or junction")
    resolved_root = root.resolve()
    files: list[Path] = []
    stack = [root]
    while stack:
        current = stack.pop()
        for child in sorted(current.iterdir(), key=lambda item: item.name):
            if _is_link(child):
                raise ValueError("snapshot contains a symlink or junction")
            if not child.resolve().is_relative_to(resolved_root):
                raise ValueError("snapshot entry escapes snapshot directory")
            if child.is_dir():
                stack.append(child)
            elif child.is_file():
                files.append(child)
            else:
                raise ValueError("snapshot contains an unsupported filesystem entry")
    files.sort(key=lambda item: item.relative_to(root).as_posix())
    return files


def _safe(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value in {".", ".."}
        or value.endswith((".", " "))
        or "/" in value
        or "\\" in value
        or ":" in value
        or any(ord(ch) < 32 for ch in value)
    ):
        raise ValueError("an opaque ID must not contain path separators or control characters")
    return value


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _verify_dir(path: Path, kb_id: ID, version_id: ID) -> bool:
    if _is_link(path) or not path.is_dir():
        return False
    manifest = path / MANIFEST_FILE
    if _has_link_component(path, manifest) or not manifest.is_file():
        return False
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return False
        if payload.get("kb_id") != kb_id or payload.get("version_id") != version_id:
            return False
        digests = payload.get("digests")
        if not isinstance(digests, dict) or CHUNKS_FILE not in digests:
            return False
        expected_files = {CHUNKS_FILE}
        for candidate in _iter_snapshot_files(path):
            if candidate != manifest:
                expected_files.add(candidate.relative_to(path).as_posix())
        if set(digests) != expected_files:
            return False
        for relative, expected in digests.items():
            parts = relative.split("/")
            if (
                not parts
                or any(part in {"", ".", ".."} for part in parts)
                or "\\" in relative
                or ":" in relative
                or any(ord(ch) < 32 for ch in relative)
                or not isinstance(expected, str)
                or len(expected) != 64
            ):
                return False
            candidate = path.joinpath(*parts)
            if _has_link_component(path, candidate):
                return False
            _ensure_within(candidate, path)
            if not candidate.is_file() or _digest(candidate) != expected:
                return False
        return True
    except (OSError, ValueError, TypeError):
        return False
