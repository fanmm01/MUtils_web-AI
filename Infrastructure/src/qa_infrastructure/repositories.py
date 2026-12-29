"""SQLite repositories implementing the frozen contract ports.

Each repository maps rows to contract DTOs and enforces optimistic concurrency
with ``expected_*`` comparisons. Business rules (what a change means) live in
``KBManagement``; this module only stores, compares and returns.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import TypeAdapter

from qa_contracts.answers import (
    Answer,
    AnswerTerminal,
    SubmitAnswer,
    Turn,
    parse_answer_event,
)
from qa_contracts.base import ID, Page, utc_now
from qa_contracts.errors import (
    Conflict,
    ErrorDetail,
    NotFound,
    PermissionDenied,
    ValidationFailed,
)
from qa_contracts.knowledge import (
    BlobRef,
    ConflictDecision,
    ContentKind,
    Document,
    DocumentDetail,
    ImportConflict,
    ImportPreview,
    ImportResolution,
    KnowledgeBase,
    QAPair,
    ResolveImportConflicts,
    Revision,
    Snapshot,
    SnapshotState,
    Source,
    SourceManifest,
)
from qa_contracts.models import (
    AccessScope,
    BindingOwner,
    CallResult,
    DiscoveryReport,
    InferenceBinding,
    InferenceProfile,
    InstallPreview,
    ModelCall,
    ModelQuery,
    ModelRef,
    ModelRole,
    ModelVerification,
    Presence,
    ProfileSummary,
    RuntimeKind,
    RuntimeStatus,
    UsageSummary,
)
from qa_contracts.operations import (
    Job,
    JobCommand,
    JobEvent,
    JobEventV2,
    JobKind,
    JobState,
    parse_job_event,
)

from .sqlite import SQLiteStore


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parse(value: str | None, default: Any) -> Any:
    return json.loads(value) if value else default


def _iso(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("timestamp string must not be empty")
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
    else:
        isoformat = getattr(value, "isoformat", None)
        if isoformat is None:
            raise TypeError(f"unsupported timestamp value: {type(value).__name__}")
        raw = str(isoformat()).strip()
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _kb(row: Any) -> KnowledgeBase:
    return KnowledgeBase(
        kb_id=row["kb_id"],
        name=row["name"],
        description=row["description"],
        domain_tags=_parse(row["domain_tags"], []),
        routing_examples=_parse(row["routing_examples"], []),
        active_version_id=row["active_version_id"],
        etag=row["etag"],
        updated_at=row["updated_at"],
    )


def _source(row: Any) -> Source:
    return Source(
        source_id=row["source_id"],
        kb_id=row["kb_id"],
        kind=row["kind"],
        root_id=row["root_id"],
        display_name=row["display_name"],
        revision=row["revision"],
        created_at=row["created_at"],
    )


def _revision(row: Any) -> Revision:
    blob = None
    if row["blob_digest"]:
        blob = BlobRef(
            digest=row["blob_digest"],
            size=int(row["blob_size"] or 0),
            media_type=row["blob_media_type"] or "application/octet-stream",
        )
    return Revision(
        revision_id=row["revision_id"],
        document_id=row["document_id"],
        parent_revision_id=row["parent_revision_id"],
        content_kind=ContentKind(row["content_kind"]),
        source_id=row["source_id"],
        relative_path=row["relative_path"],
        blob=blob,
        normalized_text=row["normalized_text"],
        diagnostics=_parse(row["diagnostics"], []),
        created_at=row["created_at"],
    )


def _document(row: Any) -> Document:
    return Document(
        document_id=row["document_id"],
        kb_id=row["kb_id"],
        title=row["title"],
        latest_revision_id=row["latest_revision_id"],
        content_kind=ContentKind(row["content_kind"]),
        deleted=bool(row["deleted"]),
        updated_at=row["updated_at"],
    )


def _qa(row: Any) -> QAPair:
    return QAPair(
        qa_id=row["qa_id"],
        kb_id=row["kb_id"],
        question=row["question"],
        answer=row["answer"],
        revision_id=row["revision_id"],
        deleted=bool(row["deleted"]),
        updated_at=row["updated_at"],
    )


def _snapshot(row: Any) -> Snapshot:
    fingerprint = _parse(row["embedding_fingerprint"], None)
    return Snapshot(
        version_id=row["version_id"],
        kb_id=row["kb_id"],
        parent_version_id=row["parent_version_id"],
        state=SnapshotState(row["state"]),
        indexed_file_ids=_parse(row["indexed_file_ids"], []),
        document_revisions=_parse(row["document_revisions"], {}),
        keyword_profile=row["keyword_profile"],
        keyword_index_ref=row["keyword_index_ref"],
        embedding_profile=row["embedding_profile"],
        vector_index=row["vector_index"],
        vector_index_ref=row["vector_index_ref"],
        embedding_fingerprint=fingerprint,
        created_at=row["created_at"],
    )


def _job(row: Any) -> Job:
    return Job(
        job_id=row["job_id"],
        kind=row["kind"],
        state=JobState(row["state"]),
        progress=float(row["progress"]),
        revision=int(row["revision"]),
        idempotency_key=row["idempotency_key"],
        lease_until=row["lease_until"],
        worker_id=row["worker_id"] if "worker_id" in row.keys() else None,
        result_version_id=row["result_version_id"],
        diagnostics=_parse(row["diagnostics"], []),
        error_code=row["error_code"],
        created_at=row["created_at"],
    )


class SQLiteKnowledgeRepository:
    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    async def get(self, kb_id: ID) -> KnowledgeBase:
        row = await self._store.fetchone("SELECT * FROM kbs WHERE kb_id = ?", (kb_id,))
        if row is None:
            raise NotFound("knowledge base")
        return _kb(row)

    async def list(self, limit: int = 50, cursor: str | None = None) -> Page[KnowledgeBase]:
        if limit < 1:
            raise ValueError("limit must be positive")
        rows = await self._store.fetchall(
            "SELECT * FROM kbs WHERE kb_id > ? ORDER BY kb_id LIMIT ?",
            (cursor or "", limit + 1),
        )
        items = [_kb(row) for row in rows[:limit]]
        next_cursor = items[-1].kb_id if len(rows) > limit else None
        return Page(items=items, next_cursor=next_cursor)

    async def list_authorized(
        self, kb_ids: list[str], limit: int = 50, cursor: str | None = None
    ) -> Page[KnowledgeBase]:
        """Filter the server grant in SQL before slicing or exposing a cursor."""
        if limit < 1:
            raise ValueError("limit must be positive")
        if not kb_ids:
            return Page(items=[], next_cursor=None)
        rows = await self._store.fetchall(
            "SELECT * FROM kbs WHERE kb_id > ?"
            " AND kb_id IN (SELECT value FROM json_each(?))"
            " ORDER BY kb_id LIMIT ?",
            (cursor or "", _json(kb_ids), limit + 1),
        )
        items = [_kb(row) for row in rows[:limit]]
        next_cursor = items[-1].kb_id if len(rows) > limit else None
        return Page(items=items, next_cursor=next_cursor)

    async def create(self, kb: KnowledgeBase) -> KnowledgeBase:
        async with self._store.transaction():
            existing = await self._store.fetchone("SELECT 1 FROM kbs WHERE kb_id = ?", (kb.kb_id,))
            if existing is not None:
                raise Conflict("new knowledge base", f"existing {kb.kb_id}")
            await self._store.execute(
                "INSERT INTO kbs (kb_id, name, description, domain_tags, routing_examples,"
                " active_version_id, etag, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    kb.kb_id,
                    kb.name,
                    kb.description,
                    _json(kb.domain_tags),
                    _json(kb.routing_examples),
                    kb.active_version_id,
                    kb.etag,
                    kb.updated_at.isoformat(),
                ),
            )
        return kb

    async def put(self, kb: KnowledgeBase, expected_etag: str | None) -> KnowledgeBase:
        if expected_etag is None:
            return await self.create(kb)
        async with self._store.transaction():
            row = await self._store.fetchone("SELECT etag FROM kbs WHERE kb_id = ?", (kb.kb_id,))
            if row is None:
                raise NotFound("knowledge base")
            if row["etag"] != expected_etag:
                raise Conflict(f"etag {expected_etag}", f"etag {row['etag']}")
            await self._store.execute(
                "UPDATE kbs SET name = ?, description = ?, domain_tags = ?, routing_examples = ?,"
                " active_version_id = ?, etag = ?, updated_at = ? WHERE kb_id = ?",
                (
                    kb.name,
                    kb.description,
                    _json(kb.domain_tags),
                    _json(kb.routing_examples),
                    kb.active_version_id,
                    kb.etag,
                    kb.updated_at.isoformat(),
                    kb.kb_id,
                ),
            )
        return kb

    async def delete(self, kb_id: ID, expected_etag: str | None) -> None:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT etag, active_version_id FROM kbs WHERE kb_id = ?", (kb_id,)
            )
            if row is None:
                raise NotFound("knowledge base")
            if expected_etag is not None and row["etag"] != expected_etag:
                raise Conflict(f"etag {expected_etag}", f"etag {row['etag']}")
            if row["active_version_id"] is not None or await self.has_dependents(kb_id):
                raise Conflict("empty knowledge base", "dependent content or versions exist")
            await self._store.execute("DELETE FROM kbs WHERE kb_id = ?", (kb_id,))

    async def has_dependents(self, kb_id: ID) -> bool:
        """Include tombstones/history: deleting their KB would orphan rows."""
        for table in ("sources", "documents", "qa_pairs", "snapshots"):
            row = await self._store.fetchone(
                f"SELECT 1 FROM {table} WHERE kb_id = ? LIMIT 1", (kb_id,)
            )
            if row is not None:
                return True
        return False

    async def all(self) -> list[KnowledgeBase]:
        rows = await self._store.fetchall("SELECT * FROM kbs ORDER BY kb_id")
        return [_kb(row) for row in rows]


class SQLiteSourceRepository:
    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    async def get(self, source_id: ID) -> Source:
        row = await self._store.fetchone("SELECT * FROM sources WHERE source_id = ?", (source_id,))
        if row is None:
            raise NotFound("source")
        return _source(row)

    async def list(self, kb_id: ID) -> list[Source]:
        rows = await self._store.fetchall(
            "SELECT * FROM sources WHERE kb_id = ? ORDER BY source_id", (kb_id,)
        )
        return [_source(row) for row in rows]

    async def put(self, source: Source, expected_revision: ID | None) -> Source:
        """CAS updates always mint a fresh revision; stale PATCH cannot win."""
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT kb_id, revision FROM sources WHERE source_id = ?",
                (source.source_id,),
            )
            if row is None:
                if expected_revision is not None:
                    raise NotFound("source")
                await self._store.execute(
                    "INSERT INTO sources (source_id, kb_id, kind, root_id, display_name, revision,"
                    " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        source.source_id,
                        source.kb_id,
                        source.kind,
                        source.root_id,
                        source.display_name,
                        source.revision,
                        source.created_at.isoformat(),
                    ),
                )
                return source
            if row["kb_id"] != source.kb_id:
                raise Conflict(f"source in {row['kb_id']}", f"source in {source.kb_id}")
            if expected_revision != row["revision"]:
                raise Conflict(f"revision {expected_revision}", f"revision {row['revision']}")
            new_revision = uuid.uuid4().hex
            await self._store.execute(
                "UPDATE sources SET kind = ?, root_id = ?, display_name = ?, revision = ?"
                " WHERE source_id = ? AND revision = ?",
                (
                    source.kind,
                    source.root_id,
                    source.display_name,
                    new_revision,
                    source.source_id,
                    expected_revision,
                ),
            )
            return source.model_copy(update={"revision": new_revision})

    async def remove(self, source_id: ID) -> None:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT 1 FROM sources WHERE source_id = ?", (source_id,)
            )
            if row is None:
                raise NotFound("source")
            for table, condition in (
                ("revisions", "source_id = ?"),
                ("source_baselines", "source_id = ?"),
                ("source_version_baselines", "source_id = ?"),
                ("upload_batches", "source_id = ?"),
                ("import_previews", "source_id = ?"),
            ):
                dependent = await self._store.fetchone(
                    f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1", (source_id,)
                )
                if dependent is not None:
                    raise Conflict("source without dependent data", "source history still exists")
            jobs = await self._store.fetchall(
                "SELECT payload FROM jobs WHERE kind = ?", (JobKind.IMPORT.value,)
            )
            if any(_parse(job["payload"], {}).get("source_id") == source_id for job in jobs):
                raise Conflict("source without dependent data", "source jobs still exist")
            await self._store.execute("DELETE FROM sources WHERE source_id = ?", (source_id,))

    async def get_manifest(self, source_id: ID, version_id: ID) -> SourceManifest:
        if version_id:
            row = await self._store.fetchone(
                "SELECT manifest FROM source_version_baselines"
                " WHERE source_id = ? AND version_id = ?",
                (source_id, version_id),
            )
            if row is not None:
                if row["manifest"] is None:
                    raise NotFound("source baseline")
                return SourceManifest.model_validate_json(row["manifest"])
        row = await self._store.fetchone(
            "SELECT manifest FROM source_baselines WHERE source_id = ?", (source_id,)
        )
        if row is None:
            raise NotFound("source baseline")
        return SourceManifest.model_validate_json(row["manifest"])

    async def get_current_manifest(self, source_id: ID) -> SourceManifest:
        return await self.get_manifest(source_id, "")

    async def save_manifest(
        self,
        source_id: ID,
        version_id: ID,
        manifest: SourceManifest,
        revision_overrides: dict[str, str] | None = None,
    ) -> None:
        revisions: dict[str, str] = {}
        for entry in manifest.files:
            row = await self._store.fetchone(
                "SELECT documents.latest_revision_id FROM documents JOIN revisions"
                " ON revisions.revision_id = documents.latest_revision_id"
                " WHERE revisions.source_id = ? AND revisions.relative_path = ?"
                " AND documents.deleted = 0",
                (source_id, entry.relative_path),
            )
            if row is not None:
                revisions[entry.relative_path] = row["latest_revision_id"]
        # ``keep_manual`` and an already-recorded divergence leave a *manual*
        # revision as the document's latest. Recording that as source-owned
        # would make the next import believe the manual text came from the
        # source and overwrite it; the override keeps the last source revision.
        for path, revision_id in (revision_overrides or {}).items():
            if revision_id:
                revisions[path] = revision_id
            else:
                revisions.pop(path, None)
        if version_id:
            existing = await self._store.fetchone(
                "SELECT manifest, revision_ids FROM source_version_baselines"
                " WHERE source_id = ? AND version_id = ?",
                (source_id, version_id),
            )
            if existing is None:
                await self._store.execute(
                    "INSERT INTO source_version_baselines"
                    " (source_id, version_id, manifest, revision_ids) VALUES (?, ?, ?, ?)",
                    (source_id, version_id, manifest.model_dump_json(), _json(revisions)),
                )
            elif existing["manifest"] != manifest.model_dump_json():
                raise Conflict("immutable source baseline", "version baseline changed")
        await self._store.execute(
            "INSERT INTO source_baselines (source_id, manifest, revision_ids, updated_at)"
            " VALUES (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
            " ON CONFLICT(source_id) DO UPDATE SET manifest = excluded.manifest,"
            " revision_ids = excluded.revision_ids, updated_at = excluded.updated_at",
            (source_id, manifest.model_dump_json(), _json(revisions)),
        )

    async def record_version_manifest(
        self, source_id: ID, version_id: ID, manifest: SourceManifest
    ) -> None:
        """Copy a source's current baseline without moving its global pointer."""
        row = await self._store.fetchone(
            "SELECT revision_ids FROM source_baselines WHERE source_id = ?", (source_id,)
        )
        revisions = row["revision_ids"] if row is not None else "{}"
        existing = await self._store.fetchone(
            "SELECT manifest FROM source_version_baselines WHERE source_id = ? AND version_id = ?",
            (source_id, version_id),
        )
        if existing is not None:
            if existing["manifest"] != manifest.model_dump_json():
                raise Conflict("immutable source baseline", "version baseline changed")
            return
        await self._store.execute(
            "INSERT INTO source_version_baselines"
            " (source_id, version_id, manifest, revision_ids) VALUES (?, ?, ?, ?)",
            (source_id, version_id, manifest.model_dump_json(), revisions),
        )

    async def save_current_manifest(self, source_id: ID, manifest: SourceManifest) -> None:
        """Refresh the working baseline without rewriting a sealed version."""
        revisions = await self.get_baseline_revisions(source_id)
        await self._store.execute(
            "UPDATE source_baselines SET manifest = ?, revision_ids = ?,"
            " updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE source_id = ?",
            (manifest.model_dump_json(), _json(revisions), source_id),
        )

    async def get_baseline_revisions(
        self, source_id: ID, version_id: ID | None = None
    ) -> dict[str, str]:
        if version_id:
            row = await self._store.fetchone(
                "SELECT revision_ids FROM source_version_baselines"
                " WHERE source_id = ? AND version_id = ?",
                (source_id, version_id),
            )
            if row is not None:
                return _parse(row["revision_ids"], {})
        row = await self._store.fetchone(
            "SELECT revision_ids FROM source_baselines WHERE source_id = ?", (source_id,)
        )
        if row is None:
            return {}
        return _parse(row["revision_ids"], {})

    async def is_import_revision(self, source_id: ID, relative_path: str, revision_id: ID) -> bool:
        rows = await self._store.fetchall(
            "SELECT revision_ids FROM source_version_baselines WHERE source_id = ?",
            (source_id,),
        )
        return any(
            _parse(row["revision_ids"], {}).get(relative_path) == revision_id for row in rows
        )

    async def get_active_manifest(self, source_id: ID) -> SourceManifest | None:
        """Use the active snapshot, or the working baseline before first publish."""
        version_id = await self.active_baseline_version(source_id)
        if version_id is None:
            row = await self._store.fetchone(
                "SELECT manifest FROM source_baselines WHERE source_id = ?", (source_id,)
            )
            return SourceManifest.model_validate_json(row["manifest"]) if row else None
        row = await self._store.fetchone(
            "SELECT manifest FROM source_version_baselines WHERE source_id = ? AND version_id = ?",
            (source_id, version_id),
        )
        if row is None or row["manifest"] is None:
            return None
        return SourceManifest.model_validate_json(row["manifest"])

    async def active_baseline_version(self, source_id: ID) -> str | None:
        row = await self._store.fetchone(
            "SELECT kbs.active_version_id FROM sources JOIN kbs"
            " ON kbs.kb_id = sources.kb_id WHERE sources.source_id = ?",
            (source_id,),
        )
        return row["active_version_id"] if row else None

    async def has_version_baseline(self, source_id: ID, version_id: ID) -> bool:
        row = await self._store.fetchone(
            "SELECT 1 FROM source_version_baselines WHERE source_id = ? AND version_id = ?",
            (source_id, version_id),
        )
        return row is not None

    async def capture_version_baselines(self, kb_id: ID, version_id: ID) -> None:
        """Pin each source's current baseline when this version becomes active."""
        for source in await self.list(kb_id):
            if await self.has_version_baseline(source.source_id, version_id):
                continue
            row = await self._store.fetchone(
                "SELECT manifest, revision_ids FROM source_baselines WHERE source_id = ?",
                (source.source_id,),
            )
            await self._store.execute(
                "INSERT INTO source_version_baselines"
                " (source_id, version_id, manifest, revision_ids) VALUES (?, ?, ?, ?)",
                (
                    source.source_id,
                    version_id,
                    row["manifest"] if row is not None else None,
                    row["revision_ids"] if row is not None else "{}",
                ),
            )

    async def restore_baselines(self, kb_id: ID, version_id: ID) -> None:
        """Restore source baselines saved with a snapshot during rollback."""
        for source in await self.list(kb_id):
            row = await self._store.fetchone(
                "SELECT manifest, revision_ids FROM source_version_baselines"
                " WHERE source_id = ? AND version_id = ?",
                (source.source_id, version_id),
            )
            if row is None:
                raise Conflict("snapshot source baselines", "missing version baseline")
            if row["manifest"] is None:
                await self._store.execute(
                    "DELETE FROM source_baselines WHERE source_id = ?", (source.source_id,)
                )
                continue
            await self._store.execute(
                "INSERT INTO source_baselines (source_id, manifest, revision_ids, updated_at)"
                " VALUES (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
                " ON CONFLICT(source_id) DO UPDATE SET manifest = excluded.manifest,"
                " revision_ids = excluded.revision_ids, updated_at = excluded.updated_at",
                (source.source_id, row["manifest"], row["revision_ids"]),
            )

    async def has_baseline(self, source_id: ID) -> bool:
        row = await self._store.fetchone(
            "SELECT 1 FROM source_baselines WHERE source_id = ?", (source_id,)
        )
        return row is not None

    async def get_upload_manifest(self, source_id: ID) -> SourceManifest | None:
        """Latest completed upload batch, exactly as the server verified it."""
        row = await self._store.fetchone(
            "SELECT manifest FROM upload_batches"
            " WHERE source_id = ? AND finished_at IS NOT NULL AND manifest IS NOT NULL"
            " ORDER BY finished_at DESC, batch_id LIMIT 1",
            (source_id,),
        )
        if row is None:
            return None
        return SourceManifest.model_validate_json(row["manifest"])

    async def delete_baseline(self, source_id: ID) -> None:
        await self._store.execute("DELETE FROM source_baselines WHERE source_id = ?", (source_id,))


class SQLiteContentRepository:
    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    async def get(self, document_id: ID, revision_id: ID | None = None) -> DocumentDetail:
        row = await self._store.fetchone(
            "SELECT * FROM documents WHERE document_id = ?", (document_id,)
        )
        if row is None:
            raise NotFound("document")
        document = _document(row)
        wanted = revision_id or document.latest_revision_id
        revision_row = await self._store.fetchone(
            "SELECT * FROM revisions WHERE revision_id = ? AND document_id = ?",
            (wanted, document_id),
        )
        if revision_row is None:
            raise NotFound("revision")
        return DocumentDetail(document=document, revision=_revision(revision_row))

    async def find(self, document_id: ID) -> Document | None:
        row = await self._store.fetchone(
            "SELECT * FROM documents WHERE document_id = ?", (document_id,)
        )
        return _document(row) if row else None

    async def list(self, kb_id: ID, limit: int = 50, cursor: str | None = None) -> Page[Document]:
        if limit < 1:
            raise ValueError("limit must be positive")
        rows = await self._store.fetchall(
            "SELECT * FROM documents WHERE kb_id = ? AND deleted = 0 AND document_id > ?"
            " ORDER BY document_id LIMIT ?",
            (kb_id, cursor or "", limit + 1),
        )
        items = [_document(row) for row in rows[:limit]]
        return Page(items=items, next_cursor=items[-1].document_id if len(rows) > limit else None)

    async def append_revision(
        self,
        document_id: ID,
        revision: Revision,
        expected_revision: ID | None,
        *,
        kb_id: ID,
        title: str,
    ) -> Revision:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT latest_revision_id FROM documents WHERE document_id = ?", (document_id,)
            )
            if row is None:
                if expected_revision is not None:
                    raise Conflict(f"revision {expected_revision}", "no document")
            elif expected_revision is None:
                raise Conflict("new document", f"existing {document_id}")
            elif row["latest_revision_id"] != expected_revision:
                raise Conflict(
                    f"revision {expected_revision}", f"revision {row['latest_revision_id']}"
                )
            await self._store.execute(
                "INSERT INTO revisions (revision_id, document_id, parent_revision_id,"
                " content_kind, source_id, relative_path, blob_digest, blob_size,"
                " blob_media_type, normalized_text, diagnostics, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    revision.revision_id,
                    document_id,
                    revision.parent_revision_id,
                    revision.content_kind.value,
                    revision.source_id,
                    revision.relative_path,
                    revision.blob.digest if revision.blob else None,
                    revision.blob.size if revision.blob else None,
                    revision.blob.media_type if revision.blob else None,
                    revision.normalized_text,
                    _json(revision.diagnostics),
                    revision.created_at.isoformat(),
                ),
            )
            if row is None:
                await self._store.execute(
                    "INSERT INTO documents (document_id, kb_id, title, latest_revision_id,"
                    " content_kind, deleted, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?)",
                    (
                        document_id,
                        kb_id,
                        title,
                        revision.revision_id,
                        revision.content_kind.value,
                        revision.created_at.isoformat(),
                    ),
                )
            else:
                await self._store.execute(
                    "UPDATE documents SET latest_revision_id = ?, content_kind = ?,"
                    " title = ?, deleted = 0, updated_at = ? WHERE document_id = ?",
                    (
                        revision.revision_id,
                        revision.content_kind.value,
                        title,
                        revision.created_at.isoformat(),
                        document_id,
                    ),
                )
        return revision

    async def find_by_path(self, source_id: ID, relative_path: str) -> Document | None:
        row = await self._store.fetchone(
            "SELECT documents.* FROM documents JOIN revisions"
            " ON revisions.revision_id = documents.latest_revision_id"
            " WHERE revisions.source_id = ? AND revisions.relative_path = ?",
            (source_id, relative_path),
        )
        return _document(row) if row else None

    async def latest_revision(self, document_id: ID) -> Revision:
        row = await self._store.fetchone(
            "SELECT revisions.* FROM revisions JOIN documents"
            " ON revisions.revision_id = documents.latest_revision_id"
            " WHERE documents.document_id = ?",
            (document_id,),
        )
        if row is None:
            raise NotFound("document")
        return _revision(row)

    async def mark_deleted(self, document_id: ID, expected_revision: ID | None) -> None:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT latest_revision_id FROM documents WHERE document_id = ?",
                (document_id,),
            )
            if row is None:
                raise NotFound("document")
            if expected_revision is not None and row["latest_revision_id"] != expected_revision:
                raise Conflict(
                    f"revision {expected_revision}", f"revision {row['latest_revision_id']}"
                )
            await self._store.execute(
                "UPDATE documents SET deleted = 1, updated_at ="
                " strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE document_id = ?",
                (document_id,),
            )

    async def list_active_documents(self, kb_id: ID) -> list[Document]:
        rows = await self._store.fetchall(
            "SELECT * FROM documents WHERE kb_id = ? AND deleted = 0 ORDER BY document_id",
            (kb_id,),
        )
        return [_document(row) for row in rows]


class SQLiteQARepository:
    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    async def get(self, qa_id: ID) -> QAPair:
        row = await self._store.fetchone("SELECT * FROM qa_pairs WHERE qa_id = ?", (qa_id,))
        if row is None:
            raise NotFound("qa pair")
        return _qa(row)

    async def list(self, kb_id: ID, limit: int = 50, cursor: str | None = None) -> Page[QAPair]:
        if limit < 1:
            raise ValueError("limit must be positive")
        rows = await self._store.fetchall(
            "SELECT * FROM qa_pairs WHERE kb_id = ? AND deleted = 0 AND qa_id > ?"
            " ORDER BY qa_id LIMIT ?",
            (kb_id, cursor or "", limit + 1),
        )
        items = [_qa(row) for row in rows[:limit]]
        return Page(items=items, next_cursor=items[-1].qa_id if len(rows) > limit else None)

    async def find(self, qa_id: ID) -> QAPair | None:
        row = await self._store.fetchone("SELECT * FROM qa_pairs WHERE qa_id = ?", (qa_id,))
        return _qa(row) if row else None

    async def put(self, pair: QAPair, expected_revision: ID | None) -> QAPair:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT revision_id FROM qa_pairs WHERE qa_id = ?", (pair.qa_id,)
            )
            if row is None:
                if expected_revision is not None:
                    raise NotFound("qa pair")
                await self._store.execute(
                    "INSERT INTO qa_pairs (qa_id, kb_id, question, answer, revision_id,"
                    " deleted, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?)",
                    (
                        pair.qa_id,
                        pair.kb_id,
                        pair.question,
                        pair.answer,
                        pair.revision_id,
                        pair.updated_at.isoformat(),
                    ),
                )
                return pair
            if expected_revision is not None and row["revision_id"] != expected_revision:
                raise Conflict(f"revision {expected_revision}", f"revision {row['revision_id']}")
            await self._store.execute(
                "UPDATE qa_pairs SET question = ?, answer = ?, revision_id = ?, deleted = 0,"
                " updated_at = ? WHERE qa_id = ?",
                (
                    pair.question,
                    pair.answer,
                    pair.revision_id,
                    pair.updated_at.isoformat(),
                    pair.qa_id,
                ),
            )
        return pair

    async def mark_deleted(self, qa_id: ID, expected_revision: ID | None) -> None:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT revision_id FROM qa_pairs WHERE qa_id = ?", (qa_id,)
            )
            if row is None:
                raise NotFound("qa pair")
            if expected_revision is not None and row["revision_id"] != expected_revision:
                raise Conflict(f"revision {expected_revision}", f"revision {row['revision_id']}")
            await self._store.execute(
                "UPDATE qa_pairs SET deleted = 1, updated_at ="
                " strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE qa_id = ?",
                (qa_id,),
            )

    async def list_active(self, kb_id: ID) -> list[QAPair]:
        rows = await self._store.fetchall(
            "SELECT * FROM qa_pairs WHERE kb_id = ? AND deleted = 0 ORDER BY qa_id", (kb_id,)
        )
        return [_qa(row) for row in rows]


class SQLiteSnapshotRepository:
    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    async def get(self, version_id: ID) -> Snapshot:
        row = await self._store.fetchone(
            "SELECT * FROM snapshots WHERE version_id = ?", (version_id,)
        )
        if row is None:
            raise NotFound("version")
        return _snapshot(row)

    async def list(self, kb_id: ID) -> list[Snapshot]:
        rows = await self._store.fetchall(
            "SELECT * FROM snapshots WHERE kb_id = ? ORDER BY created_at, version_id", (kb_id,)
        )
        return [_snapshot(row) for row in rows]

    async def save(self, snapshot: Snapshot) -> None:
        await self._store.execute(
            "INSERT INTO snapshots (version_id, kb_id, parent_version_id, state,"
            " indexed_file_ids, document_revisions, keyword_profile, keyword_index_ref,"
            " embedding_profile, vector_index, vector_index_ref, embedding_fingerprint,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(version_id) DO UPDATE SET state = excluded.state,"
            " indexed_file_ids = excluded.indexed_file_ids,"
            " document_revisions = excluded.document_revisions,"
            " keyword_profile = excluded.keyword_profile,"
            " keyword_index_ref = excluded.keyword_index_ref,"
            " embedding_profile = excluded.embedding_profile,"
            " vector_index = excluded.vector_index,"
            " vector_index_ref = excluded.vector_index_ref,"
            " embedding_fingerprint = excluded.embedding_fingerprint",
            (
                snapshot.version_id,
                snapshot.kb_id,
                snapshot.parent_version_id,
                snapshot.state.value,
                _json(snapshot.indexed_file_ids),
                _json(snapshot.document_revisions),
                snapshot.keyword_profile,
                snapshot.keyword_index_ref,
                snapshot.embedding_profile,
                snapshot.vector_index,
                snapshot.vector_index_ref,
                (
                    _json(snapshot.embedding_fingerprint.model_dump(mode="json"))
                    if snapshot.embedding_fingerprint is not None
                    else None
                ),
                snapshot.created_at.isoformat(),
            ),
        )

    async def compare_and_swap_active(
        self, kb_id: ID, expected_active: ID | None, target: ID
    ) -> bool:
        async with self._store.transaction():
            row = await self._store.fetchone("SELECT * FROM kbs WHERE kb_id = ?", (kb_id,))
            if row is None:
                raise NotFound("knowledge base")
            if row["active_version_id"] != expected_active:
                return False
            now = utc_now()
            payload = json.dumps(
                [
                    kb_id,
                    row["name"],
                    row["description"],
                    _parse(row["domain_tags"], []),
                    _parse(row["routing_examples"], []),
                    target,
                    now.isoformat(),
                ],
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
            etag = hashlib.sha256(payload).hexdigest()
            await self._store.execute(
                "UPDATE kbs SET active_version_id = ?, etag = ?, updated_at = ? WHERE kb_id = ?",
                (target, etag, now.isoformat(), kb_id),
            )
        return True


class SQLiteJobRepository:
    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    async def enqueue(self, command: JobCommand, key: str) -> Job:
        """Enqueue once. An active job with the same dedupe key wins.

        The lookup-then-insert runs inside one write transaction, and a partial
        unique index over active states backs it, so two concurrent confirmations
        for the same target/model cannot both start a transfer.
        """
        async with self._store.transaction():
            if command.idempotency_key:
                row = await self._store.fetchone(
                    "SELECT * FROM jobs WHERE kind = ? AND idempotency_key = ?",
                    (command.kind.value, command.idempotency_key),
                )
                if row is not None:
                    return _job(row)
            if command.dedupe_key is not None:
                row = await self._store.fetchone(
                    "SELECT * FROM jobs WHERE kind = ? AND dedupe_key = ?"
                    " AND state IN (?, ?, ?) ORDER BY created_at, job_id LIMIT 1",
                    (
                        command.kind.value,
                        command.dedupe_key,
                        JobState.QUEUED.value,
                        JobState.RUNNING.value,
                        JobState.CANCEL_REQUESTED.value,
                    ),
                )
                if row is not None:
                    return _job(row)
            await self._store.execute(
                "INSERT INTO jobs (job_id, kind, state, progress, revision, idempotency_key,"
                " diagnostics, payload, created_at, dedupe_key)"
                " VALUES (?, ?, ?, 0, 0, ?, '[]', ?,"
                " strftime('%Y-%m-%dT%H:%M:%fZ','now'), ?)",
                (
                    key,
                    command.kind.value,
                    JobState.QUEUED.value,
                    command.idempotency_key,
                    _json(command.payload),
                    command.dedupe_key,
                ),
            )
            row = await self._store.fetchone("SELECT * FROM jobs WHERE job_id = ?", (key,))
            assert row is not None
            return _job(row)

    async def get(self, job_id: ID) -> Job:
        row = await self._store.fetchone("SELECT * FROM jobs WHERE job_id = ?", (job_id,))
        if row is None:
            raise NotFound("job")
        return _job(row)

    async def list_active(self, kind: str) -> list[Job]:
        """Queued/running jobs of one kind, for same-target install dedupe."""
        rows = await self._store.fetchall(
            "SELECT * FROM jobs WHERE kind = ? AND state IN (?, ?, ?)"
            " ORDER BY created_at, job_id",
            (
                kind,
                JobState.QUEUED.value,
                JobState.RUNNING.value,
                JobState.CANCEL_REQUESTED.value,
            ),
        )
        return [_job(row) for row in rows]

    async def find_by_idempotency(self, kind: str, key: str) -> Job | None:
        row = await self._store.fetchone(
            "SELECT * FROM jobs WHERE kind = ? AND idempotency_key = ?",
            (kind, key),
        )
        return _job(row) if row is not None else None

    async def payload(self, job_id: ID) -> dict[str, object]:
        row = await self._store.fetchone("SELECT payload FROM jobs WHERE job_id = ?", (job_id,))
        if row is None:
            raise NotFound("job")
        return _parse(row["payload"], {})

    async def list_state(self, kind: str, state: JobState) -> list[Job]:
        rows = await self._store.fetchall(
            "SELECT * FROM jobs WHERE kind = ? AND state = ? ORDER BY created_at, job_id",
            (kind, state.value),
        )
        return [_job(row) for row in rows]

    async def claim(self, kind: str, worker_id: str, lease_until: object) -> Job | None:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT * FROM jobs WHERE kind = ? AND state = ?"
                " ORDER BY created_at, job_id LIMIT 1",
                (kind, JobState.QUEUED.value),
            )
            if row is None:
                return None
            await self._store.execute(
                "UPDATE jobs SET state = ?, lease_until = ?, worker_id = ?, revision = revision + 1"
                " WHERE job_id = ? AND state = ?",
                (
                    JobState.RUNNING.value,
                    _iso(lease_until),
                    worker_id,
                    row["job_id"],
                    JobState.QUEUED.value,
                ),
            )
            fresh = await self._store.fetchone(
                "SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)
            )
            return _job(fresh) if fresh else None

    async def renew_lease(self, job_id: ID, worker_id: ID, lease_until: object) -> bool:
        now = _iso(utc_now())
        new_lease = _iso(lease_until)
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT lease_until FROM jobs"
                " WHERE job_id = ? AND worker_id = ? AND state IN (?, ?)",
                (
                    job_id,
                    worker_id,
                    JobState.RUNNING.value,
                    JobState.CANCEL_REQUESTED.value,
                ),
            )
            if row is None or row["lease_until"] is None:
                return False
            current_lease = _iso(row["lease_until"])
            if current_lease is None or now is None or current_lease <= now:
                return False
            return bool(
                await self._store.execute(
                    "UPDATE jobs SET lease_until = ?"
                    " WHERE job_id = ? AND worker_id = ? AND state IN (?, ?)",
                    (
                        new_lease,
                        job_id,
                        worker_id,
                        JobState.RUNNING.value,
                        JobState.CANCEL_REQUESTED.value,
                    ),
                )
            )

    async def update(self, job: Job, expected_revision: int) -> Job:
        async with self._store.transaction():
            updated = await self._store.execute(
                "UPDATE jobs SET state = ?, progress = ?, lease_until = ?, worker_id = ?,"
                " result_version_id = ?, diagnostics = ?, error_code = ?,"
                " revision = revision + 1 WHERE job_id = ? AND revision = ?",
                (
                    job.state.value,
                    job.progress,
                    _iso(job.lease_until),
                    job.worker_id,
                    job.result_version_id,
                    _json([d.model_dump() for d in job.diagnostics]),
                    job.error_code,
                    job.job_id,
                    expected_revision,
                ),
            )
            if not updated:
                fresh = await self._store.fetchone(
                    "SELECT revision FROM jobs WHERE job_id = ?", (job.job_id,)
                )
                if fresh is None:
                    raise NotFound("job")
                raise Conflict(f"revision {expected_revision}", f"revision {fresh['revision']}")
            row = await self._store.fetchone("SELECT * FROM jobs WHERE job_id = ?", (job.job_id,))
            assert row is not None
            return _job(row)

    async def update_with_event(
        self,
        job: Job,
        expected_revision: int,
        event: JobEvent | JobEventV2,
        *,
        worker_id: ID | None = None,
    ) -> Job:
        async with self._store.transaction():
            previous = await self._store.fetchone(
                "SELECT state, worker_id, lease_until, revision FROM jobs WHERE job_id = ?",
                (job.job_id,),
            )
            if previous is None:
                raise NotFound("job")
            if previous["revision"] != expected_revision:
                raise Conflict(f"revision {expected_revision}", f"revision {previous['revision']}")
            if previous["worker_id"] is not None and worker_id is None:
                raise Conflict("active worker lease", "worker identity is required")
            if worker_id is not None:
                current_lease = _iso(previous["lease_until"])
                now = _iso(utc_now())
                if (
                    previous["worker_id"] != worker_id
                    or previous["state"]
                    not in (
                        JobState.RUNNING.value,
                        JobState.CANCEL_REQUESTED.value,
                    )
                    or current_lease is None
                    or now is None
                    or current_lease <= now
                ):
                    raise Conflict("active worker lease", "lease lost or expired")
                if (
                    previous["state"] == JobState.CANCEL_REQUESTED.value
                    and job.state not in (JobState.CANCELLED, JobState.OUTCOME_UNKNOWN)
                ):
                    raise Conflict("cancelled job", "cancellation is pending")
            updated = await self._store.execute(
                "UPDATE jobs SET state = ?, progress = ?, lease_until = ?, worker_id = ?,"
                " result_version_id = ?, diagnostics = ?, error_code = ?,"
                " revision = revision + 1 WHERE job_id = ? AND revision = ?",
                (
                    job.state.value,
                    job.progress,
                    _iso(job.lease_until),
                    job.worker_id,
                    job.result_version_id,
                    _json([d.model_dump() for d in job.diagnostics]),
                    job.error_code,
                    job.job_id,
                    expected_revision,
                ),
            )
            if not updated:
                fresh = await self._store.fetchone(
                    "SELECT revision FROM jobs WHERE job_id = ?", (job.job_id,)
                )
                if fresh is None:
                    raise NotFound("job")
                raise Conflict(f"revision {expected_revision}", f"revision {fresh['revision']}")
            row = await self._store.fetchone(
                "SELECT COALESCE(MAX(seq), 0) AS seq FROM job_events WHERE job_id = ?",
                (job.job_id,),
            )
            stored = event.model_copy(
                update={"job_id": job.job_id, "seq": int(row["seq"] or 0) + 1}
            )
            await self._store.execute(
                "INSERT INTO job_events (job_id, seq, event) VALUES (?, ?, ?)",
                (job.job_id, stored.seq, stored.model_dump_json()),
            )
            fresh = await self._store.fetchone("SELECT * FROM jobs WHERE job_id = ?", (job.job_id,))
            assert fresh is not None
            return _job(fresh)

    async def recover(self, now: object) -> list[Job]:
        """Recover work whose worker disappeared.

        A RUNNING job whose lease expired goes back to QUEUED. A
        CANCEL_REQUESTED job whose lease expired becomes CANCELLED: the worker
        is gone, and it is no longer honest to say a stop is still pending.
        """
        cutoff = _iso(now)
        async with self._store.transaction():
            candidates = await self._store.fetchall(
                "SELECT * FROM jobs WHERE state IN (?, ?) AND lease_until IS NOT NULL",
                (JobState.RUNNING.value, JobState.CANCEL_REQUESTED.value),
            )
            rows = [
                row
                for row in candidates
                if cutoff is not None
                and (lease := _iso(row["lease_until"])) is not None
                and lease < cutoff
            ]
            recovered: list[Job] = []
            for row in rows:
                if row["kind"] == JobKind.MODEL_INSTALL.value:
                    # An install that lost its worker mid-transfer cannot be
                    # claimed stopped: layers may be partially written. The
                    # honest recovery result is ``outcome_unknown``, and the
                    # runtime catalog decides whether the model is usable.
                    recovered.append(
                        await self._recover_install_unknown(row)
                    )
                    continue
                if row["state"] == JobState.RUNNING.value:
                    await self._store.execute(
                        "UPDATE jobs SET state = ?, lease_until = NULL, worker_id = NULL,"
                        " revision = revision + 1 WHERE job_id = ?",
                        (JobState.QUEUED.value, row["job_id"]),
                    )
                else:
                    event_row = await self._store.fetchone(
                        "SELECT COALESCE(MAX(seq), 0) AS seq FROM job_events WHERE job_id = ?",
                        (row["job_id"],),
                    )
                    seq = int(event_row["seq"] or 0) + 1
                    event = JobEvent(
                        job_id=row["job_id"],
                        seq=seq,
                        event="job.cancelled",
                        diagnostic="worker lease expired while cancelling",
                    )
                    await self._store.execute(
                        "UPDATE jobs SET state = ?, lease_until = NULL, worker_id = NULL,"
                        " revision = revision + 1 WHERE job_id = ?",
                        (JobState.CANCELLED.value, row["job_id"]),
                    )
                    await self._store.execute(
                        "INSERT INTO job_events (job_id, seq, event) VALUES (?, ?, ?)",
                        (row["job_id"], seq, event.model_dump_json()),
                    )
                fresh = await self._store.fetchone(
                    "SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)
                )
                if fresh:
                    recovered.append(_job(fresh))
            return recovered

    async def _recover_install_unknown(self, row: Any) -> Job:
        from qa_contracts.operations import JobEventV2

        event_row = await self._store.fetchone(
            "SELECT COALESCE(MAX(seq), 0) AS seq FROM job_events WHERE job_id = ?",
            (row["job_id"],),
        )
        seq = int(event_row["seq"] or 0) + 1
        event = JobEventV2(
            job_id=row["job_id"],
            seq=seq,
            event="job.outcome_unknown",
            diagnostic=(
                "worker lease expired during a model transfer; reconcile the "
                "runtime before retrying"
            ),
        )
        await self._store.execute(
            "UPDATE jobs SET state = ?, lease_until = NULL, worker_id = NULL,"
            " revision = revision + 1 WHERE job_id = ?",
            (JobState.OUTCOME_UNKNOWN.value, row["job_id"]),
        )
        await self._store.execute(
            "INSERT INTO job_events (job_id, seq, event) VALUES (?, ?, ?)",
            (row["job_id"], seq, event.model_dump_json()),
        )
        fresh = await self._store.fetchone(
            "SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)
        )
        assert fresh is not None
        return _job(fresh)

    async def append_event(
        self, job_id: ID, event: JobEvent | JobEventV2
    ) -> JobEvent | JobEventV2:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT MAX(seq) AS seq FROM job_events WHERE job_id = ?", (job_id,)
            )
            seq = int(row["seq"] or 0) + 1
            stored = event.model_copy(update={"job_id": job_id, "seq": seq})
            await self._store.execute(
                "INSERT INTO job_events (job_id, seq, event) VALUES (?, ?, ?)",
                (job_id, seq, stored.model_dump_json()),
            )
            return stored

    async def read_events(
        self, job_id: ID, after: int, limit: int
    ) -> list[JobEvent | JobEventV2]:
        rows = await self._store.fetchall(
            "SELECT event FROM job_events WHERE job_id = ? AND seq > ? ORDER BY seq LIMIT ?",
            (job_id, after, limit),
        )
        # Persisted v1 rows stay readable unchanged; new cancel/unknown rows are v2.
        return [parse_job_event(_parse(row["event"], {})) for row in rows]


class SQLiteModelRepository:
    """SQLite persistence for observed runtime state and immutable model config."""

    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    async def list_runtimes(self) -> list[RuntimeStatus]:
        rows = await self._store.fetchall("SELECT status FROM runtime_statuses ORDER BY target_id")
        return [RuntimeStatus.model_validate_json(row["status"]) for row in rows]

    async def save_discovery(self, report: DiscoveryReport) -> None:
        async with self._store.transaction():
            await self._store.execute(
                "INSERT INTO model_discoveries (report_id, host_id, observed_at, report)"
                " VALUES (?, ?, ?, ?)",
                (
                    report.report_id,
                    report.host_id,
                    report.observed_at.isoformat(),
                    report.model_dump_json(),
                ),
            )
            for status in report.runtimes:
                await self._store.execute(
                    "INSERT INTO runtime_statuses (target_id, kind, status, observed_at)"
                    " VALUES (?, ?, ?, ?) ON CONFLICT(target_id) DO UPDATE SET"
                    " kind = excluded.kind, status = excluded.status,"
                    " observed_at = excluded.observed_at",
                    (
                        status.target_id,
                        status.kind.value,
                        status.model_dump_json(),
                        status.observed_at.isoformat(),
                    ),
                )

    async def get_model(self, model_id: ID) -> ModelRef:
        row = await self._store.fetchone(
            "SELECT model_ref FROM model_refs WHERE model_id = ?", (model_id,)
        )
        if row is None:
            raise NotFound("model")
        return ModelRef.model_validate_json(row["model_ref"])

    async def list_models(self, query: object) -> Page[ModelRef]:

        if not isinstance(query, ModelQuery):
            raise ValidationFailed([ErrorDetail(field="query", reason="must be ModelQuery")])
        clauses: list[str] = []
        params: list[object] = []
        if query.runtime_target_id:
            clauses.append("runtime_target_id = ?")
            params.append(query.runtime_target_id)
        if query.cursor:
            clauses.append("model_id > ?")
            params.append(query.cursor)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        # Verified roles live inside the model_ref JSON, so the role filter runs
        # in Python over the full ordered candidate set. Filtering only one SQL
        # page after LIMIT returned ``[]`` with no cursor even when matching
        # models existed further on. The candidate set is the local catalog
        # (bounded by installed models), so reading it before slicing is safe.
        rows = await self._store.fetchall(
            f"SELECT model_id, model_ref FROM model_refs{where} ORDER BY model_id",
            tuple(params),
        )
        wanted_role = getattr(query, "role", None)
        matched = [
            model
            for model in (ModelRef.model_validate_json(row["model_ref"]) for row in rows)
            if wanted_role is None or wanted_role in model.verified_roles
        ]
        values = matched[: query.limit]
        next_cursor = (
            values[-1].model_id if len(matched) > query.limit and values else None
        )
        return Page(items=values, next_cursor=next_cursor)

    async def _is_remote_target(self, model: ModelRef, remote: bool | None) -> bool:
        if remote is not None:
            return remote
        runtime_row = await self._store.fetchone(
            "SELECT kind FROM runtime_statuses WHERE target_id = ?",
            (model.runtime_target_id,),
        )
        if runtime_row is not None:
            return runtime_row["kind"] == RuntimeKind.OPENAI_COMPATIBLE.value
        if model.installed == Presence.PRESENT or model.downloaded == Presence.PRESENT:
            return False
        target = model.runtime_target_id.casefold()
        return not target.startswith(
            ("ollama", "lm-studio", "lm_studio", "llama-cpp", "llama_cpp", "local")
        )

    async def save_model(self, model: ModelRef, *, remote: bool | None = None) -> None:
        """Persist an observation, keeping verification tied to the same bytes.

        A fresh discovery builds a ``ModelRef`` with no roles, so writing it
        verbatim made a rediscovered model look unverified and could drop it out
        of ``/readyz``. Verification belongs to the runtime + digest it tested:
        it survives rediscovery of the same identity and is cleared only when
        the digest or runtime target changed.
        """
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT model_ref FROM model_refs WHERE model_id = ?", (model.model_id,)
            )
            verified_roles = []
            locally_adapted_roles = []
            if row is not None:
                previous = ModelRef.model_validate_json(row["model_ref"])
                if previous.runtime_target_id == model.runtime_target_id:
                    # Local adapters do not depend on model bytes at all, so
                    # they survive any rediscovery of the same tag.
                    locally_adapted_roles = list(previous.locally_adapted_roles)
                    same_resolved = (
                        model.identity_status == "resolved"
                        and previous.identity_status == "resolved"
                        and previous.digest == model.digest
                    )
                    same_remote = (
                        previous.identity_status == "unresolved"
                        and model.identity_status == "unresolved"
                        and previous.digest is None
                        and model.digest is None
                        and model.deployment_revision == previous.deployment_revision
                        and (
                            model.deployment_revision is not None
                            or await self._is_remote_target(model, remote)
                        )
                    )
                    if same_resolved or same_remote:
                        verified_roles = list(previous.verified_roles)
            stored = model.model_copy(
                update={
                    "verified_roles": verified_roles,
                    "locally_adapted_roles": locally_adapted_roles,
                }
            )
            await self._store.execute(
                "INSERT INTO model_refs"
                " (model_id, runtime_target_id, exact_tag, model_ref, observed_at)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT(model_id) DO UPDATE SET"
                " runtime_target_id = excluded.runtime_target_id,"
                " exact_tag = excluded.exact_tag,"
                " model_ref = excluded.model_ref, observed_at = excluded.observed_at",
                (
                    stored.model_id,
                    stored.runtime_target_id,
                    stored.exact_tag,
                    stored.model_dump_json(),
                    _iso(utc_now()),
                ),
            )

    async def replace_model_catalog(self, target_id: ID, models: list[ModelRef]) -> None:
        """Publish one complete set of models advertised by a remote target."""
        async with self._store.transaction():
            wanted = {model.model_id for model in models}
            rows = await self._store.fetchall(
                "SELECT model_id FROM model_refs WHERE runtime_target_id = ?", (target_id,)
            )
            for row in rows:
                if row["model_id"] not in wanted:
                    await self._store.execute(
                        "DELETE FROM model_refs WHERE model_id = ?", (row["model_id"],)
                    )
            for model in models:
                await self.save_model(model, remote=True)

    async def get_profile(self, profile_id: ID, revision: ID | None) -> InferenceProfile:
        if revision is None:
            row = await self._store.fetchone(
                "SELECT profile FROM inference_profiles WHERE profile_id = ?"
                " AND disabled = 0 ORDER BY created_at DESC, revision DESC LIMIT 1",
                (profile_id,),
            )
        else:
            row = await self._store.fetchone(
                "SELECT profile FROM inference_profiles WHERE profile_id = ?"
                " AND revision = ? AND disabled = 0",
                (profile_id, revision),
            )
        if row is None:
            raise NotFound("inference profile")
        return InferenceProfile.model_validate_json(row["profile"])

    async def models_with_verified_role(
        self, role: str, target_id: str | None = None
    ) -> list[ModelRef]:
        """Models whose current catalog row still advertises the verified role."""
        rows = await self._store.fetchall(
            "SELECT model_ref FROM model_refs ORDER BY model_id"
        )
        verified = []
        for row in rows:
            model = ModelRef.model_validate_json(row["model_ref"])
            if target_id is not None and model.runtime_target_id != target_id:
                continue
            if role in {item.value for item in model.verified_roles}:
                verified.append(model)
        return verified

    async def get_profile_by_role(self, role: str, policy: str) -> InferenceProfile | None:
        """Newest enabled profile binding ``role`` under ``policy``.

        Vector indexing needs one server-owned embedding profile; returning None
        lets the caller keep snapshots keyword-only rather than guess.
        """
        rows = await self._store.fetchall(
            "SELECT profile FROM inference_profiles WHERE disabled = 0"
            " ORDER BY created_at DESC, revision DESC"
        )
        for row in rows:
            profile = InferenceProfile.model_validate_json(row["profile"])
            if profile.policy_default.value != policy:
                continue
            if role in {item.value for item in profile.roles}:
                return profile
        return None

    async def list_profiles(self, access: AccessScope) -> Page[ProfileSummary]:
        if not isinstance(access, AccessScope):
            raise PermissionDenied("list inference profiles")
        if not access.allowed_profile_ids:
            return Page(items=[])
        placeholders = ",".join("?" for _ in access.allowed_profile_ids)
        rows = await self._store.fetchall(
            "SELECT profile FROM inference_profiles WHERE disabled = 0 AND profile_id IN ("
            + placeholders
            + ") ORDER BY profile_id, created_at DESC",
            tuple(access.allowed_profile_ids),
        )
        latest: dict[str, InferenceProfile] = {}
        for row in rows:
            profile = InferenceProfile.model_validate_json(row["profile"])
            latest.setdefault(profile.profile_id, profile)
        return Page(
            items=[
                ProfileSummary(
                    profile_id=profile.profile_id,
                    revision=profile.revision,
                    policy_default=profile.policy_default,
                    role_names=list(profile.roles),
                )
                for profile in latest.values()
            ]
        )

    async def put_profile(
        self, profile: InferenceProfile, expected_revision: ID | None
    ) -> InferenceProfile:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT revision FROM inference_profiles WHERE profile_id = ?"
                " AND disabled = 0 ORDER BY created_at DESC, revision DESC LIMIT 1",
                (profile.profile_id,),
            )
            actual = row["revision"] if row else None
            if actual != expected_revision:
                raise Conflict(
                    f"profile revision {expected_revision}", f"profile revision {actual}"
                )
            existing = await self._store.fetchone(
                "SELECT 1 FROM inference_profiles WHERE profile_id = ? AND revision = ?",
                (profile.profile_id, profile.revision),
            )
            if existing is not None:
                raise Conflict("a new immutable profile revision", "revision was reused")
            try:
                await self._store.execute(
                    "INSERT INTO inference_profiles"
                    " (profile_id, revision, disabled, profile, created_at)"
                    " VALUES (?, ?, 0, ?, ?)",
                    (
                        profile.profile_id,
                        profile.revision,
                        profile.model_dump_json(),
                        _iso(profile.created_at),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict("a new immutable profile revision", "revision was reused") from exc
        return profile

    async def disable_profile(self, profile_id: ID, expected_revision: ID) -> InferenceProfile:
        """Disable the profile as a selectable default; history stays readable.

        ``expected_revision`` is a CAS against the latest revision, but the
        disable covers every revision of the profile: an older row must not
        silently become the default again after a disable.
        """
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT revision, profile FROM inference_profiles WHERE profile_id = ?"
                " AND disabled = 0 ORDER BY created_at DESC, revision DESC LIMIT 1",
                (profile_id,),
            )
            if row is None:
                raise Conflict(
                    f"profile revision {expected_revision}", "profile changed or missing"
                )
            if row["revision"] != expected_revision:
                raise Conflict(
                    f"profile revision {expected_revision}",
                    f"profile revision {row['revision']}",
                )
            await self._store.execute(
                "UPDATE inference_profiles SET disabled = 1 WHERE profile_id = ?",
                (profile_id,),
            )
        return InferenceProfile.model_validate_json(row["profile"])

    async def save_preview(self, preview: InstallPreview) -> None:
        await self._store.execute(
            "INSERT INTO install_previews (preview_id, principal_id, target_id, model_ref,"
            " preview_hash, expires_at, preview) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                preview.preview_id,
                preview.principal_id,
                preview.target_id,
                preview.model_ref,
                preview.preview_hash,
                preview.expires_at.isoformat(),
                preview.model_dump_json(),
            ),
        )

    async def get_preview(self, preview_id: ID) -> InstallPreview:
        row = await self._store.fetchone(
            "SELECT preview FROM install_previews WHERE preview_id = ?", (preview_id,)
        )
        if row is None:
            raise NotFound("install preview")
        return InstallPreview.model_validate_json(row["preview"])

    async def save_verification(
        self, result: ModelVerification, *, model_digest: str | None = None,
        deployment_revision: str | None = None, remote: bool = False,
    ) -> None:
        """Merge one role test into the advertised set; never clear untested roles.

        A verification only speaks for the roles it actually exercised. Overwriting
        the whole set made a later generator-only run erase an earlier embedder
        verification (and the reverse), so ``/readyz`` and profile building saw a
        model lose capabilities nobody had disproved. Roles that failed this run
        are still removed; roles absent from it are kept, but only while the
        catalog row still describes the identity this verification tested.
        """
        async with self._store.transaction():
            await self._store.execute(
                "INSERT INTO model_verifications (model_id, target_id, runtime_version,"
                " verified_at, result, model_digest) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    result.model_id,
                    result.target_id,
                    result.runtime_version,
                    result.verified_at.isoformat(),
                    result.model_dump_json(),
                    model_digest,
                ),
            )
            row = await self._store.fetchone(
                "SELECT model_ref FROM model_refs WHERE model_id = ?",
                (result.model_id,),
            )
            if row is not None:
                model = ModelRef.model_validate_json(row["model_ref"])
                # Verification is only meaningful for the bytes it tested.
                same_identity = (
                    model_digest is not None
                    and model.identity_status == "resolved"
                    and model.digest == model_digest
                ) or (
                    remote and model.runtime_target_id == result.target_id
                    and model.deployment_revision == deployment_revision
                )
                tested = {role.value for role in result.verified_roles}
                tested |= {role.value for role in result.failed_roles}
                # Locally adapted roles are neither proven nor disproven by a
                # runtime probe; they must not clear a role nor be cleared as if
                # they had failed.
                tested |= {role.value for role in result.locally_adapted_roles}
                kept = [
                    role
                    for role in model.verified_roles
                    if role.value not in tested and same_identity
                ]
                successful = {role.value for role in result.verified_roles}
                advertised = successful | {role.value for role in kept}
                adapted = {role.value for role in model.locally_adapted_roles}
                adapted |= {role.value for role in result.locally_adapted_roles}
                updated = model.model_copy(
                    update={
                        "verified_roles": [
                            role for role in ModelRole if role.value in advertised
                        ],
                        "locally_adapted_roles": [
                            role for role in ModelRole if role.value in adapted
                        ],
                    }
                )
                await self._store.execute(
                    "UPDATE model_refs SET model_ref = ? WHERE model_id = ?",
                    (updated.model_dump_json(), result.model_id),
                )

    async def save_binding(self, owner: BindingOwner, binding: InferenceBinding) -> None:
        await self._store.execute(
            "INSERT INTO inference_bindings (binding_id, owner_kind, owner_id, created_at, binding)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                binding.binding_id,
                owner.owner_kind,
                owner.owner_id,
                binding.created_at.isoformat(),
                binding.model_dump_json(),
            ),
        )

    async def get_binding(self, binding_id: ID) -> InferenceBinding:
        row = await self._store.fetchone(
            "SELECT binding FROM inference_bindings WHERE binding_id = ?", (binding_id,)
        )
        if row is None:
            raise NotFound("inference binding")
        return InferenceBinding.model_validate_json(row["binding"])

    async def get_binding_for_owner(
        self, owner_kind: str, owner_id: ID
    ) -> InferenceBinding:
        row = await self._store.fetchone(
            "SELECT binding FROM inference_bindings WHERE owner_kind = ? AND owner_id = ?"
            " ORDER BY created_at DESC, binding_id DESC LIMIT 1",
            (owner_kind, owner_id),
        )
        if row is None:
            raise NotFound("inference binding")
        return InferenceBinding.model_validate_json(row["binding"])


class SQLiteModelCallRepository:
    """Per-step model call audit; unknown calls are never silently replayed."""

    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    async def begin(self, call: ModelCall) -> ModelCall:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT call_id, state FROM model_calls WHERE owner_kind = ?"
                " AND owner_id = ? AND role = ? AND step = ?",
                (call.owner.owner_kind, call.owner.owner_id, call.role.value, call.step),
            )
            if row is not None:
                raise Conflict("a new model call step", f"existing call state {row['state']}")
            await self._store.execute(
                "INSERT INTO model_calls"
            " (call_id, owner_kind, owner_id, role, step, state, started_at)"
                " VALUES (?, ?, ?, ?, ?, 'started', ?)",
                (
                    call.call_id,
                    call.owner.owner_kind,
                    call.owner.owner_id,
                    call.role.value,
                    call.step,
                    call.started_at.isoformat(),
                ),
            )
        return call

    async def get(self, call_id: ID) -> ModelCall:
        row = await self._store.fetchone("SELECT * FROM model_calls WHERE call_id = ?", (call_id,))
        if row is None:
            raise NotFound("model call")
        return ModelCall(
            call_id=row["call_id"],
            owner=BindingOwner(owner_kind=row["owner_kind"], owner_id=row["owner_id"]),
            role=row["role"],
            step=row["step"],
            started_at=row["started_at"],
        )

    async def finish(self, call_id: ID, result: CallResult, expected_state: str) -> ModelCall:
        if result.call_id != call_id or result.outcome == "unknown":
            raise ValidationFailed(
                [ErrorDetail(field="call_id", reason="result must match a known call")]
            )
        changed = await self._store.execute(
            "UPDATE model_calls SET state = ?, finished_at = ?, input_tokens = ?,"
            " output_tokens = ? WHERE call_id = ? AND state = ?",
            (
                result.outcome,
                utc_now().isoformat(),
                result.input_tokens,
                result.output_tokens,
                call_id,
                expected_state,
            ),
        )
        if not changed:
            row = await self._store.fetchone(
                "SELECT state FROM model_calls WHERE call_id = ?",
                (call_id,),
            )
            if row is None:
                raise NotFound("model call")
            raise Conflict(f"call state {expected_state}", f"call state {row['state']}")
        return await self.get(call_id)

    async def mark_unknown(self, call_id: ID, reason: str) -> ModelCall:
        changed = await self._store.execute(
            "UPDATE model_calls SET state = 'unknown', finished_at = ?, diagnostic = ?"
            " WHERE call_id = ? AND state = 'started'",
            (utc_now().isoformat(), _safe_diagnostic(reason), call_id),
        )
        if not changed:
            row = await self._store.fetchone(
                "SELECT state FROM model_calls WHERE call_id = ?",
                (call_id,),
            )
            if row is None:
                raise NotFound("model call")
            if row["state"] != "unknown":
                raise Conflict("call state started", f"call state {row['state']}")
        return await self.get(call_id)

    async def summarize(self, owner: BindingOwner) -> UsageSummary:
        row = await self._store.fetchone(
            "SELECT COUNT(*) AS calls, COALESCE(SUM(input_tokens), 0) AS input_tokens,"
            " COALESCE(SUM(output_tokens), 0) AS output_tokens FROM model_calls"
            " WHERE owner_kind = ? AND owner_id = ?",
            (owner.owner_kind, owner.owner_id),
        )
        return UsageSummary(
            owner=owner,
            calls=int(row["calls"] or 0),
            input_tokens=int(row["input_tokens"] or 0),
            output_tokens=int(row["output_tokens"] or 0),
        )


def _safe_diagnostic(reason: str) -> str:
    # Do not persist endpoint credentials, local paths, or provider response bodies.
    return " ".join(reason.split())[:240]


class SQLiteImportPreviewRepository:
    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    async def save(
        self,
        preview: ImportPreview,
        manifest: SourceManifest,
        *,
        mode: str,
        baseline_hash: str = "",
    ) -> None:
        await self._store.execute(
            "INSERT INTO import_previews (preview_id, kb_id, source_id, mode, preview_hash,"
            " added, modified, removed, conflicts, conflict_details, manifest,"
            " baseline_hash, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(preview_id) DO UPDATE SET preview_hash = excluded.preview_hash,"
            " baseline_hash = excluded.baseline_hash",
            (
                preview.preview_id,
                preview.kb_id,
                manifest.source_id,
                mode,
                preview.preview_hash,
                _json(preview.added),
                _json(preview.modified),
                _json(preview.removed),
                _json(preview.conflicts),
                _json([item.model_dump(mode="json") for item in preview.conflict_details]),
                manifest.model_dump_json(),
                baseline_hash,
                preview.created_at.isoformat(),
            ),
        )

    async def get(self, preview_id: ID) -> tuple[ImportPreview, SourceManifest, str, str]:
        row = await self._store.fetchone(
            "SELECT * FROM import_previews WHERE preview_id = ?", (preview_id,)
        )
        if row is None:
            raise NotFound("import preview")
        return _preview(row)

    async def find(
        self, kb_id: ID, source_id: ID, expected_hash: str
    ) -> tuple[ImportPreview, SourceManifest, str, str] | None:
        """Locate the latest preview matching an apply request's hash."""
        row = await self._store.fetchone(
            "SELECT * FROM import_previews WHERE kb_id = ? AND source_id = ?"
            " AND preview_hash = ? ORDER BY created_at DESC, preview_id LIMIT 1",
            (kb_id, source_id, expected_hash),
        )
        return _preview(row) if row else None


def _preview(row: Any) -> tuple[ImportPreview, SourceManifest, str, str]:
    keys = row.keys() if hasattr(row, "keys") else []
    details = (
        [ImportConflict.model_validate(item) for item in _parse(row["conflict_details"], [])]
        if "conflict_details" in keys
        else []
    )
    preview = ImportPreview(
        preview_id=row["preview_id"],
        kb_id=row["kb_id"],
        preview_hash=row["preview_hash"],
        added=_parse(row["added"], []),
        modified=_parse(row["modified"], []),
        removed=_parse(row["removed"], []),
        conflicts=_parse(row["conflicts"], []),
        conflict_details=details,
        created_at=row["created_at"],
    )
    manifest = SourceManifest.model_validate_json(row["manifest"])
    baseline = row["baseline_hash"] if "baseline_hash" in keys else ""
    return preview, manifest, row["mode"], baseline or ""


class SQLiteUploadRepository:
    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    async def begin(
        self, batch_id: ID, source_id: ID, selection: object, files: list[dict[str, object]]
    ) -> None:
        await self._store.execute(
            "INSERT INTO upload_batches (batch_id, source_id, selection, files, created_at)"
            " VALUES (?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            (batch_id, source_id, _json(selection), _json(files)),
        )

    async def get(self, batch_id: ID) -> dict[str, object]:
        row = await self._store.fetchone(
            "SELECT * FROM upload_batches WHERE batch_id = ?", (batch_id,)
        )
        if row is None:
            raise NotFound("upload batch")
        keys = row.keys()
        return {
            "batch_id": row["batch_id"],
            "source_id": row["source_id"],
            "selection": _parse(row["selection"], {}),
            "files": _parse(row["files"], []),
            "manifest": row["manifest"] if "manifest" in keys else None,
            "finished_at": row["finished_at"],
        }

    async def record_part(self, batch_id: ID, relative_path: str, digest: str, size: int) -> None:
        await self._store.execute(
            "INSERT INTO upload_parts (batch_id, relative_path, digest, size)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(batch_id, relative_path) DO UPDATE SET digest = excluded.digest,"
            " size = excluded.size",
            (batch_id, relative_path, digest, size),
        )

    async def parts(self, batch_id: ID) -> dict[str, tuple[str, int]]:
        rows = await self._store.fetchall(
            "SELECT relative_path, digest, size FROM upload_parts WHERE batch_id = ?",
            (batch_id,),
        )
        return {row["relative_path"]: (row["digest"], int(row["size"])) for row in rows}

    async def finish(self, batch_id: ID, manifest: SourceManifest | None = None) -> None:
        await self._store.execute(
            "UPDATE upload_batches SET finished_at ="
            " strftime('%Y-%m-%dT%H:%M:%fZ','now'), manifest = ? WHERE batch_id = ?",
            (manifest.model_dump_json() if manifest is not None else None, batch_id),
        )


#: Conflict decisions are a discriminated union; the raw JSON is persisted as-is.
_DECISIONS = TypeAdapter(list[ConflictDecision])
#: A resolution is short-lived evidence about one preview.
RESOLUTION_TTL_MINUTES = 15


class SQLiteImportResolutionRepository:
    """Immutable conflict resolutions, keyed by principal + idempotency key.

    This class stores and compares; deciding *whether* a decision set still
    matches live revisions belongs to ``KBManagement``. The uniqueness rule is a
    database constraint, so two concurrent replays cannot both insert.
    """

    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    async def find_by_key(self, principal_id: ID, idempotency_key: str) -> ImportResolution | None:
        """The record already stored for this principal/key, if any.

        The service calls this first so a replay returns the original decision
        even after the underlying revisions moved on.
        """
        row = await self._store.fetchone(
            "SELECT * FROM import_resolutions WHERE principal_id = ? AND idempotency_key = ?",
            (principal_id, idempotency_key),
        )
        return _resolution(row) if row is not None else None

    async def resolve_authorized(
        self,
        request: ResolveImportConflicts,
        access: AccessScope,
        idempotency_key: str,
        request_hash: str | None = None,
    ) -> ImportResolution:
        """Persist one authorized decision set, replaying the original record.

        Preview/revision CAS is enforced by the caller *before* this call; this
        method is the atomic, permission-checked write and the identity of a
        replay. ``request_hash`` is computed by the domain layer (which owns the
        canonical normalization); a different body under the same key conflicts.
        """
        if not access.can_manage_kb or request.kb_id not in access.kb_ids:
            raise PermissionDenied("resolve import conflicts")
        if not idempotency_key.strip():
            raise ValidationFailed(
                [ErrorDetail(field="Idempotency-Key", reason="must not be empty")]
            )
        request_hash = request_hash or _default_request_hash(request)
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT * FROM import_resolutions WHERE principal_id = ? AND idempotency_key = ?",
                (access.principal_id, idempotency_key),
            )
            if row is not None:
                stored = _resolution(row)
                if stored.request_hash != request_hash:
                    raise Conflict(
                        f"idempotency key {idempotency_key} for a different request",
                        f"original request {stored.request_hash}",
                    )
                return stored
            now = utc_now()
            resolution = ImportResolution(
                resolution_id=f"res_{uuid.uuid4().hex}",
                kb_id=request.kb_id,
                preview_id=request.preview_id,
                preview_hash=request.expected_preview_hash,
                source_id=request.source_id,
                principal_id=access.principal_id,
                request_hash=request_hash,
                expected_active_version_id=request.expected_active_version_id,
                decisions=list(request.decisions),
                created_at=now,
                expires_at=now + timedelta(minutes=RESOLUTION_TTL_MINUTES),
            )
            await self._store.execute(
                "INSERT INTO import_resolutions (resolution_id, kb_id, source_id,"
                " preview_id, preview_hash, principal_id, idempotency_key, request_hash,"
                " expected_active_version_id, decisions, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    resolution.resolution_id,
                    resolution.kb_id,
                    resolution.source_id,
                    resolution.preview_id,
                    resolution.preview_hash,
                    resolution.principal_id,
                    idempotency_key,
                    resolution.request_hash,
                    resolution.expected_active_version_id,
                    _json([item.model_dump(mode="json") for item in resolution.decisions]),
                    resolution.created_at.isoformat(),
                    resolution.expires_at.isoformat(),
                ),
            )
            return resolution

    async def get(self, resolution_id: ID) -> ImportResolution:
        row = await self._store.fetchone(
            "SELECT * FROM import_resolutions WHERE resolution_id = ?", (resolution_id,)
        )
        if row is None:
            raise NotFound("import resolution")
        return _resolution(row)

    async def get_authorized(
        self, resolution_id: ID, principal_id: ID, kb_id: ID, source_id: ID
    ) -> ImportResolution:
        """A resolution is readable only by its own subject and preview scope."""
        record = await self.get(resolution_id)
        if (record.principal_id, record.kb_id, record.source_id) != (
            principal_id,
            kb_id,
            source_id,
        ):
            raise PermissionDenied("use import resolution")
        return record

    async def save_divergence(
        self,
        *,
        resolution_id: ID,
        kb_id: ID,
        source_id: ID,
        relative_path: str,
        document_id: ID,
        source_digest: str | None,
        manual_revision_id: ID,
    ) -> None:
        """Record that a source path intentionally diverges from the manual copy.

        A later import must still see the divergence; it is resolved by the next
        explicit decision, never by silently overwriting the manual revision.
        """
        async with self._store.transaction():
            await self._store.execute(
                "INSERT INTO source_divergences (divergence_id, resolution_id, kb_id,"
                " source_id, relative_path, document_id, source_digest,"
                " manual_revision_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
                " ON CONFLICT(source_id, relative_path) DO UPDATE SET"
                " resolution_id = excluded.resolution_id, kb_id = excluded.kb_id,"
                " document_id = excluded.document_id, source_digest = excluded.source_digest,"
                " manual_revision_id = excluded.manual_revision_id",
                (
                    f"div_{uuid.uuid4().hex}",
                    resolution_id,
                    kb_id,
                    source_id,
                    relative_path,
                    document_id,
                    source_digest,
                    manual_revision_id,
                ),
            )

    async def clear_divergence(self, source_id: ID, relative_path: str) -> None:
        """A source-owned import supersedes an older keep_manual divergence."""
        await self._store.execute(
            "DELETE FROM source_divergences WHERE source_id = ? AND relative_path = ?",
            (source_id, relative_path),
        )

    async def divergences(self, source_id: ID) -> dict[str, dict[str, object]]:
        rows = await self._store.fetchall(
            "SELECT * FROM source_divergences WHERE source_id = ?", (source_id,)
        )
        return {row["relative_path"]: dict(row) for row in rows}


def _default_request_hash(request: ResolveImportConflicts) -> str:
    """Stable fallback identity; the domain passes its canonical hash instead."""
    payload = {
        "kb_id": request.kb_id,
        "source_id": request.source_id,
        "preview_id": request.preview_id,
        "expected_preview_hash": request.expected_preview_hash,
        "expected_active_version_id": request.expected_active_version_id,
        "decisions": sorted(
            (item.model_dump(mode="json") for item in request.decisions),
            key=lambda item: (str(item["source_id"]), str(item["relative_path"])),
        ),
    }
    encoded = _json(payload).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _resolution(row: Any) -> ImportResolution:
    return ImportResolution(
        resolution_id=row["resolution_id"],
        kb_id=row["kb_id"],
        preview_id=row["preview_id"],
        preview_hash=row["preview_hash"],
        source_id=row["source_id"],
        principal_id=row["principal_id"],
        request_hash=row["request_hash"],
        expected_active_version_id=row["expected_active_version_id"],
        decisions=list(_DECISIONS.validate_python(_parse(row["decisions"], []))),
        created_at=row["created_at"],
        expires_at=row["expires_at"],
    )


class SQLiteIdempotencyRepository:
    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    async def claim(
        self, principal_id: ID, operation: str, key: str, request_hash: str, job_id: ID
    ) -> ID | None:
        """Return the original job for a replay; raise when the request changed."""
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT request_hash, job_id FROM idempotency"
                " WHERE principal_id = ? AND operation = ? AND key = ?",
                (principal_id, operation, key),
            )
            if row is not None:
                if row["request_hash"] != request_hash:
                    raise Conflict(
                        f"idempotency key {key} for a different request",
                        f"original request {row['request_hash']}",
                    )
                return str(row["job_id"])
            await self._store.execute(
                "INSERT INTO idempotency (principal_id, operation, key, request_hash, job_id,"
                " created_at) VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                (principal_id, operation, key, request_hash, job_id),
            )
            return None


class SQLiteConversationRepository:
    """Durable sessions, immutable answers and persisted answer events."""

    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    @staticmethod
    def _session(row: Any) -> Any:
        from qa_contracts.answers import Session
        from qa_contracts.selection import HistoryPolicy, RetrievalSelection

        return Session(
            session_id=row["session_id"],
            principal_id=row["principal_id"],
            selection=TypeAdapter(RetrievalSelection).validate_python(
                _parse(row["selection"], {})
            ),
            scope_revision=int(row["scope_revision"]),
            history_policy=HistoryPolicy(row["history_policy"]),
            inference=TypeAdapter(__import__(
                "qa_contracts.models", fromlist=["InferenceSelection"]
            ).InferenceSelection).validate_python(
                _parse(row["inference"], {})
            ),
            inference_revision=int(row["inference_revision"]),
            created_at=row["created_at"],
        )

    @staticmethod
    def _answer(row: Any) -> Answer:
        payload = _parse(row["answer"], {})
        return Answer.model_validate(payload)

    async def get_session(self, session_id: ID) -> Any:
        row = await self._store.fetchone(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        )
        if row is None:
            raise NotFound("session")
        return self._session(row)

    async def create_session(self, session: Any) -> Any:
        await self._store.execute(
            "INSERT INTO sessions (session_id, principal_id, selection, scope_revision,"
            " history_policy, inference, inference_revision, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session.session_id,
                session.principal_id,
                _json(session.selection.model_dump(mode="json")),
                session.scope_revision,
                session.history_policy.value,
                _json(session.inference.model_dump(mode="json")),
                session.inference_revision,
                session.created_at.isoformat(),
            ),
        )
        return session

    async def update_selection(
        self,
        session_id: ID,
        selection: Any,
        history_policy: Any,
        expected_scope_revision: int,
    ) -> Any:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            )
            if row is None:
                raise NotFound("session")
            if int(row["scope_revision"]) != expected_scope_revision:
                raise Conflict(
                    f"scope revision {expected_scope_revision}",
                    f"scope revision {row['scope_revision']}",
                )
            await self._store.execute(
                "UPDATE sessions SET selection = ?, scope_revision = ?, history_policy = ?"
                " WHERE session_id = ?",
                (
                    _json(selection.model_dump(mode="json")),
                    expected_scope_revision + 1,
                    history_policy.value,
                    session_id,
                ),
            )
            return self._session(await self._store.fetchone(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ))

    async def update_inference(
        self, session_id: ID, inference: Any, expected_inference_revision: int
    ) -> Any:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            )
            if row is None:
                raise NotFound("session")
            if int(row["inference_revision"]) != expected_inference_revision:
                raise Conflict(
                    f"inference revision {expected_inference_revision}",
                    f"inference revision {row['inference_revision']}",
                )
            await self._store.execute(
                "UPDATE sessions SET inference = ?, inference_revision = ?"
                " WHERE session_id = ?",
                (
                    _json(inference.model_dump(mode="json")),
                    expected_inference_revision + 1,
                    session_id,
                ),
            )
            return self._session(await self._store.fetchone(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ))

    async def get_answer(self, answer_id: ID) -> Answer:
        row = await self._store.fetchone(
            "SELECT * FROM answers WHERE answer_id = ?", (answer_id,)
        )
        if row is None:
            raise NotFound("answer")
        return self._answer(row)

    async def find_idempotent(
        self,
        principal_id: ID,
        operation: str,
        key: str,
        session_id: str | None = None,
    ) -> Answer | None:
        if operation != "answer":
            return None
        if session_id is not None:
            row = await self._store.fetchone(
                "SELECT * FROM answers WHERE principal_id = ? AND session_id = ?"
                " AND idempotency_key = ?",
                (principal_id, session_id, key),
            )
        else:
            row = await self._store.fetchone(
                "SELECT * FROM answers WHERE principal_id = ? AND idempotency_key = ?"
                " ORDER BY rowid ASC LIMIT 1",
                (principal_id, key),
            )
        return self._answer(row) if row is not None else None

    async def request_hash_for(self, answer_id: ID) -> str | None:
        """The hash the answer was accepted with; ``Answer`` never exposes it."""
        row = await self._store.fetchone(
            "SELECT request_hash FROM answers WHERE answer_id = ?", (answer_id,)
        )
        return row["request_hash"] if row is not None else None

    async def list_turns(self, session_id: ID) -> list[Turn]:
        rows = await self._store.fetchall(
            "SELECT * FROM answers WHERE session_id = ? ORDER BY created_at, answer_id",
            (session_id,),
        )
        return [self._turn(row, self._answer(row)) for row in rows]

    @staticmethod
    def _turn(row: Any, answer: Answer) -> Turn:
        from qa_contracts.answers import PinnedTurn

        base = Turn(
            turn_id=row["answer_id"],
            answer_id=row["answer_id"],
            question=row["question"],
            answer_text=answer.text,
            answer_points=answer.answer_points,
            source_evidence=answer.source_evidence,
            answer_mode=answer.answer_mode,
            coverage_note=answer.coverage_note,
            trace_id=answer.trace_id,
            incomplete=answer.incomplete,
            terminal=AnswerTerminal(row["status"]),
            created_at=row["created_at"],
        )
        segment_id = row["segment_id"] if "segment_id" in row.keys() else None
        if (
            base.terminal != AnswerTerminal.COMPLETED
            or answer.answer_mode in {"source_only", "partial"}
            or answer.resolved_scope is None
            or answer.effective_inference is None
            or not segment_id
        ):
            return base
        return PinnedTurn(
            **base.model_dump(),
            scope_revision=int(row["scope_revision"]),
            inference_revision=int(row["inference_revision"]),
            resolved_scope=answer.resolved_scope,
            effective_inference=answer.effective_inference,
            binding_id=(
                answer.binding.binding_id if answer.binding is not None else row["binding_id"]
            ),
            segment_id=segment_id,
        )

    async def prior_answer_context(
        self, session_id: ID, answer_id: ID,
    ) -> list[tuple[Answer, Turn, int, int]]:
        """Last eight finished predecessors in submission order, including degraded answers."""
        rows = await self._store.fetchall(
            "SELECT previous.* FROM answers AS previous JOIN answers AS current"
            " ON current.answer_id = ? AND current.session_id = previous.session_id"
            " WHERE previous.session_id = ? AND previous.rowid < current.rowid"
            " AND previous.status IN ('completed', 'failed')"
            " ORDER BY previous.rowid DESC LIMIT 8",
            (answer_id, session_id),
        )
        context = []
        for row in reversed(rows):
            answer = self._answer(row)
            context.append(
                (
                    answer, self._turn(row, answer), int(row["scope_revision"]),
                    int(row["inference_revision"]),
                )
            )
        return context

    async def set_answer_segment(
        self, answer_id: ID, segment_id: str, resolved_scope: Any, result: Answer
    ) -> None:
        """Record the immutable history segment and the pinned scope on completion."""
        await self._store.execute(
            "UPDATE answers SET segment_id = ?, answer = ? WHERE answer_id = ?",
            (segment_id, result.model_dump_json(), answer_id),
        )

    async def accept_answer(
        self,
        session_id: ID,
        request: SubmitAnswer,
        effective_selection: Any,
        scope_revision: int,
        effective_inference: Any,
        inference_revision: int,
        key: str,
        request_hash: str,
        *,
        binding: Any = None,
        access: Any = None,
    ) -> Answer:
        async with self._store.transaction():
            session = await self.get_session(session_id)
            # §5.2: the recorded idempotency answer wins over the current
            # session defaults. A replay after a PATCH must return the original
            # answer even though its recorded revisions no longer match the
            # session, rather than becoming a spurious conflict.
            if key:
                row = await self._store.fetchone(
                    "SELECT * FROM answers WHERE principal_id = ? AND session_id = ?"
                    " AND idempotency_key = ?",
                    (session.principal_id, session_id, key),
                )
                if row is not None:
                    existing = self._answer(row)
                    if row["request_hash"] != request_hash:
                        raise Conflict(
                            f"idempotency key {key} for a different request",
                            f"original request {row['request_hash']}",
                        )
                    return existing
            # The caller resolved defaults from an earlier read. If a PATCH
            # committed in between, recording the passed revisions would pin a
            # new answer to superseded defaults; fail so the caller re-resolves
            # inside the next attempt (§3.5, §5.2).
            if (
                int(session.scope_revision) != scope_revision
                or int(session.inference_revision) != inference_revision
            ):
                raise Conflict(
                    "session revision"
                    f" {scope_revision}/{inference_revision}",
                    f"session revision"
                    f" {session.scope_revision}/{session.inference_revision}",
                )
            answer_id = f"answer_{uuid.uuid4().hex}"
            answer = Answer(
                answer_id=answer_id,
                session_id=session_id,
                question=request.question,
                requested_selection=effective_selection,
                effective_inference=effective_inference,
                status=AnswerTerminal.PENDING,
            )
            await self._store.execute(
                "INSERT INTO answers (answer_id, session_id, principal_id, question,"
                " status, answer, effective_selection, scope_revision, effective_inference,"
                " inference_revision, idempotency_key, request_hash, created_at,"
                " binding_id, access_scope)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    answer_id,
                    session_id,
                    session.principal_id,
                    request.question,
                    answer.status.value,
                    answer.model_dump_json(),
                    _json(effective_selection.model_dump(mode="json")),
                    scope_revision,
                    _json(effective_inference.model_dump(mode="json")),
                    inference_revision,
                    key or None,
                    request_hash or None,
                    answer.created_at.isoformat(),
                    getattr(binding, "binding_id", None),
                    _json(access.model_dump(mode="json")) if access is not None else None,
                ),
            )
            return answer

    async def answer_execution(self, answer_id: ID) -> dict[str, Any]:
        """Everything frozen at acceptance, needed to execute without the session."""
        row = await self._store.fetchone(
            "SELECT binding_id, access_scope, scope_revision, inference_revision"
            " FROM answers WHERE answer_id = ?",
            (answer_id,),
        )
        if row is None:
            raise NotFound("answer")
        return {
            "binding_id": row["binding_id"],
            "access": (
                AccessScope.model_validate(_parse(row["access_scope"], {}))
                if row["access_scope"]
                else None
            ),
            "scope_revision": int(row["scope_revision"]),
            "inference_revision": int(row["inference_revision"]),
        }

    async def bind_inference(
        self, answer_id: ID, prepared: Any, binding: Any, expected_state: str
    ) -> Answer:
        return await self._update_answer(answer_id, expected_state, {
            "binding": binding,
        })

    async def bind_scope(
        self, answer_id: ID, result: Any, expected_state: str
    ) -> Answer:
        return await self._update_answer(answer_id, expected_state, {
            "selection_result": result,
        })

    async def cancel_answer(self, answer_id: ID, expected_state: str) -> Answer:
        return await self._update_answer(
            answer_id, expected_state, {"status": AnswerTerminal.CANCELLED}
        )

    async def _update_answer(
        self, answer_id: ID, expected_state: str, changes: dict[str, Any]
    ) -> Answer:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT * FROM answers WHERE answer_id = ?", (answer_id,)
            )
            if row is None:
                raise NotFound("answer")
            current = self._answer(row)
            if current.status.value != expected_state:
                raise Conflict(
                    f"answer state {expected_state}", f"answer state {current.status.value}"
                )
            updated = current.model_copy(update=changes)
            await self._store.execute(
                "UPDATE answers SET status = ?, answer = ? WHERE answer_id = ?",
                (updated.status.value, updated.model_dump_json(), answer_id),
            )
            return updated

    async def append_event(self, answer_id: ID, event: Any) -> Any:
        async with self._store.transaction():
            await self._store.execute(
                "INSERT INTO answer_events (answer_id, seq, event, created_at)"
                " VALUES (?, ?, ?, ?)",
                (
                    answer_id,
                    event.seq,
                    event.model_dump_json(),
                    event.timestamp.isoformat(),
                ),
            )
            return event

    async def read_events(
        self, answer_id: ID, after: int, limit: int
    ) -> list[Any]:
        rows = await self._store.fetchall(
            "SELECT event FROM answer_events WHERE answer_id = ? AND seq > ?"
            " ORDER BY seq LIMIT ?",
            (answer_id, after, limit),
        )
        events: list[Any] = []
        for row in rows:
            payload = _parse(row["event"], {})
            events.append(parse_answer_event(payload))
        return events

    async def finalize_answer(
        self, answer_id: ID, result: Answer, expected_state: str
    ) -> Answer:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT status FROM answers WHERE answer_id = ?", (answer_id,)
            )
            if row is None:
                raise NotFound("answer")
            if row["status"] != expected_state:
                raise Conflict(
                    f"answer state {expected_state}", f"answer state {row['status']}"
                )
            await self._store.execute(
                "UPDATE answers SET status = ?, answer = ? WHERE answer_id = ?",
                (result.status.value, result.model_dump_json(), answer_id),
            )
            return result

    async def finalize_answer_with_event(
        self,
        answer_id: ID,
        result: Answer,
        expected_state: str,
        event: Any,
        *,
        segment_id: str | None = None,
        unanswered_issue: dict[str, Any] | None = None,
    ) -> Answer:
        """Commit the terminal row and its terminal event together.

        A client that can read the terminal event therefore always reads a
        terminal row, and a crash cannot leave a completed answer without its
        terminal event (or the reverse). When the answer was refused, the same
        transaction also records the issue for a question nobody answered;
        ``answer_id`` is its key, so a replay or a restart cannot duplicate it.
        """
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT status FROM answers WHERE answer_id = ?", (answer_id,)
            )
            if row is None:
                raise NotFound("answer")
            if row["status"] != expected_state:
                raise Conflict(
                    f"answer state {expected_state}", f"answer state {row['status']}"
                )
            if segment_id is None:
                await self._store.execute(
                    "UPDATE answers SET status = ?, answer = ? WHERE answer_id = ?",
                    (result.status.value, result.model_dump_json(), answer_id),
                )
            else:
                await self._store.execute(
                    "UPDATE answers SET status = ?, answer = ?, segment_id = ?"
                    " WHERE answer_id = ?",
                    (result.status.value, result.model_dump_json(), segment_id, answer_id),
                )
            await self._store.execute(
                "INSERT INTO answer_events (answer_id, seq, event, created_at)"
                " VALUES (?, ?, ?, ?)",
                (
                    answer_id,
                    event.seq,
                    event.model_dump_json(),
                    event.timestamp.isoformat(),
                ),
            )
            if unanswered_issue is not None:
                await self._record_unanswered_issue(answer_id, unanswered_issue)
            return result

    async def _record_unanswered_issue(
        self, answer_id: ID, issue: dict[str, Any]
    ) -> None:
        """Insert the automatic issue exactly once, keyed by its answer."""
        from qa_contracts.operations import IssueStatus

        reason = issue.get("reason", "")
        row = await self._store.fetchone(
            "SELECT issue_id FROM issues WHERE answer_id = ?", (answer_id,)
        )
        if row is not None:
            if reason:
                await self._store.execute(
                    "UPDATE issues SET reason = ?, revision = revision + 1"
                    " WHERE issue_id = ? AND reason = ''",
                    (reason, row["issue_id"]),
                )
            return
        await self._store.execute(
            "INSERT INTO issues (issue_id, answer_id, question, status,"
            " linked_version_id, linked_revision_id, revision, created_at, source, reason)"
            " VALUES (?, ?, ?, ?, NULL, NULL, 0, strftime('%Y-%m-%dT%H:%M:%fZ','now'), ?, ?)",
            (
                str(issue["issue_id"]),
                answer_id,
                str(issue.get("question") or ""),
                IssueStatus.OPEN.value,
                issue["source"].value,
                reason,
            ),
        )


class SQLiteFeedbackRepository:
    """Feedback records and manually handled issues; no auto-trust of feedback."""

    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    @staticmethod
    def _feedback(row: Any) -> Any:
        from qa_contracts.operations import Feedback, FeedbackSource

        return Feedback(
            feedback_id=row["feedback_id"],
            answer_id=row["answer_id"],
            principal_id=row["principal_id"],
            rating=row["rating"],
            comment=row["comment"],
            source=FeedbackSource(row["source"] or FeedbackSource.USER_DISLIKE.value),
            answer_revision_id=(
                row["answer_revision_id"] if "answer_revision_id" in row.keys() else None
            ),
            question=(row["question"] if "question" in row.keys() else "") or "",
            request_hash=(row["request_hash"] if "request_hash" in row.keys() else None),
            created_at=row["created_at"],
        )

    async def find_feedback(
        self, principal_id: ID, answer_id: ID, idempotency_key: str
    ) -> Any | None:
        row = await self._store.fetchone(
            "SELECT * FROM feedback WHERE principal_id = ? AND answer_id = ?"
            " AND idempotency_key = ?",
            (principal_id, answer_id, idempotency_key),
        )
        return self._feedback(row) if row is not None else None

    async def upsert(
        self, feedback: object, *, idempotency_key: str | None = None
    ) -> object:
        await self._store.execute(
            "INSERT INTO feedback (feedback_id, answer_id, principal_id, rating, comment,"
            " created_at, source, answer_revision_id, question, request_hash,"
            " idempotency_key)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(feedback_id) DO UPDATE SET rating = excluded.rating,"
            " comment = excluded.comment",
            (
                feedback.feedback_id,
                feedback.answer_id,
                feedback.principal_id,
                feedback.rating,
                feedback.comment,
                feedback.created_at.isoformat(),
                feedback.source.value,
                feedback.answer_revision_id,
                feedback.question,
                feedback.request_hash,
                idempotency_key,
            ),
        )
        return feedback

    async def record_feedback(
        self, feedback: Any, *, idempotency_key: str | None, create_issue: bool
    ) -> Any:
        """Commit the feedback and its issue as one durable, replayable operation."""
        from qa_contracts.operations import Issue, IssueStatus

        async with self._store.transaction():
            if idempotency_key is not None:
                existing = await self.find_feedback(
                    feedback.principal_id, feedback.answer_id, idempotency_key
                )
                if existing is not None:
                    if existing.request_hash != feedback.request_hash:
                        raise Conflict(
                            f"idempotency key {idempotency_key} for different feedback",
                            "a different rating or comment was recorded for this key",
                        )
                    return existing
            await self.upsert(feedback, idempotency_key=idempotency_key)
            if create_issue:
                issue = await self.find_issue_by_answer(feedback.answer_id)
                if issue is None:
                    await self.create_issue(
                        Issue(
                            issue_id=f"issue_{uuid.uuid4().hex}",
                            answer_id=feedback.answer_id,
                            question=feedback.question,
                            status=IssueStatus.OPEN,
                            revision=0,
                            source=feedback.source,
                            feedback_id=feedback.feedback_id,
                        )
                    )
                elif issue.feedback_id is None:
                    await self.update_issue(
                        issue.model_copy(update={"feedback_id": feedback.feedback_id}),
                        issue.revision,
                    )
            return feedback

    async def find_issue_by_answer(self, answer_id: ID) -> Any | None:
        row = await self._store.fetchone(
            "SELECT issue_id FROM issues WHERE answer_id = ? ORDER BY created_at LIMIT 1",
            (answer_id,),
        )
        return await self.get_issue(row["issue_id"]) if row is not None else None

    async def find_retest(
        self, principal_id: ID, issue_id: ID, idempotency_key: str
    ) -> dict[str, str] | None:
        """The answer a previous retest recorded for this key, if any."""
        row = await self._store.fetchone(
            "SELECT request_hash, answer_id FROM issue_retests"
            " WHERE principal_id = ? AND issue_id = ? AND idempotency_key = ?",
            (principal_id, issue_id, idempotency_key),
        )
        if row is None:
            return None
        return {"request_hash": str(row["request_hash"]), "answer_id": str(row["answer_id"])}

    async def record_retest_key(
        self,
        principal_id: ID,
        issue_id: ID,
        idempotency_key: str,
        request_hash: str,
        answer_id: ID,
    ) -> None:
        """Bind a retest key to its answer; a concurrent replay becomes a conflict."""
        async with self._store.transaction():
            if await self.find_retest(principal_id, issue_id, idempotency_key) is not None:
                raise Conflict(
                    f"idempotency key {idempotency_key} for a different retest",
                    "another retest already recorded this key",
                )
            await self._store.execute(
                "INSERT INTO issue_retests (principal_id, issue_id, idempotency_key,"
                " request_hash, answer_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                (principal_id, issue_id, idempotency_key, request_hash, answer_id),
            )

    async def create_issue(self, issue: object) -> object:
        await self._store.execute(
            "INSERT INTO issues (issue_id, answer_id, question, status, linked_version_id,"
            " linked_revision_id, revision, created_at, source, feedback_id,"
            " assigned_principal_id, resolution_note, resolved_by, resolved_at,"
            " retest_answer_id, retest_requested_at, reason, supplement_verified)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                issue.issue_id,
                issue.answer_id,
                issue.question,
                issue.status.value,
                issue.linked_version_id,
                issue.linked_revision_id,
                issue.revision,
                issue.created_at.isoformat(),
                issue.source.value,
                issue.feedback_id,
                issue.assigned_principal_id,
                issue.resolution_note,
                issue.resolved_by,
                _iso(issue.resolved_at),
                issue.retest_answer_id,
                _iso(issue.retest_requested_at),
                issue.reason,
                issue.supplement_verified,
            ),
        )
        return issue

    async def get_issue(self, issue_id: ID) -> object:
        row = await self._store.fetchone("SELECT * FROM issues WHERE issue_id = ?", (issue_id,))
        if row is None:
            raise NotFound("issue")
        return self._issue_row(row)

    @staticmethod
    def _issue_filters(query: object) -> tuple[list[str], list[object]]:
        clauses: list[str] = []
        params: list[object] = []
        status = getattr(query, "status", None)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        source = getattr(query, "source", None)
        if source is not None:
            clauses.append("source = ?")
            params.append(source.value)
        reason = getattr(query, "refusal_reason", None)
        if reason:
            clauses.append("source = ? AND reason = ?")
            params.extend(("refused_answer", reason))
        return clauses, params

    async def issue_stats(self, query: object) -> dict:
        clauses, params = self._issue_filters(query)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._store.fetchall(
            "SELECT source, CASE WHEN source = 'refused_answer' THEN reason ELSE '' END AS cause,"
            f" COUNT(*) AS count FROM issues{where} GROUP BY source, cause",
            tuple(params),
        )
        sources: dict[str, int] = {}
        reasons: dict[str, int] = {}
        for row in rows:
            source, reason, count = row["source"], row["cause"], row["count"]
            sources[source] = sources.get(source, 0) + count
            if reason:
                reasons[reason] = reasons.get(reason, 0) + count
        return {"total": sum(sources.values()), "sources": sources, "refusal_reasons": reasons}

    async def list_issues(self, query: object) -> Page[object]:
        limit = int(getattr(query, "limit", 50))
        if limit < 1:
            raise ValueError("limit must be positive")
        clauses, params = self._issue_filters(query)
        cursor = getattr(query, "cursor", None)
        if cursor is not None:
            clauses.append("issue_id > ?")
            params.append(cursor)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._store.fetchall(
            f"SELECT * FROM issues{where} ORDER BY issue_id LIMIT ?",
            (*params, limit + 1),
        )
        # One query for the page: re-reading every issue by id was N+1 and made
        # a large page serialize N extra SQLite round-trips.
        items = [self._issue_row(row) for row in rows[:limit]]
        next_cursor = items[-1].issue_id if len(rows) > limit else None
        return Page(items=items, next_cursor=next_cursor)

    @staticmethod
    def _issue_row(row: Any) -> object:
        from qa_contracts.operations import FeedbackSource, Issue, IssueStatus

        return Issue(
            issue_id=row["issue_id"],
            answer_id=row["answer_id"],
            question=row["question"],
            status=IssueStatus(row["status"]),
            linked_version_id=row["linked_version_id"],
            linked_revision_id=row["linked_revision_id"],
            revision=int(row["revision"]),
            source=FeedbackSource(row["source"] or FeedbackSource.USER_DISLIKE.value),
            feedback_id=row["feedback_id"],
            reason=row["reason"],
            supplement_verified=bool(row["supplement_verified"]),
            assigned_principal_id=row["assigned_principal_id"],
            resolution_note=row["resolution_note"] or "",
            resolved_by=row["resolved_by"],
            resolved_at=row["resolved_at"],
            retest_answer_id=row["retest_answer_id"],
            retest_requested_at=row["retest_requested_at"],
            created_at=row["created_at"],
        )

    async def update_issue(self, issue: object, expected_revision: int) -> object:
        async with self._store.transaction():
            row = await self._store.fetchone(
                "SELECT revision FROM issues WHERE issue_id = ?", (issue.issue_id,)
            )
            if row is None:
                raise NotFound("issue")
            if int(row["revision"]) != expected_revision:
                raise Conflict(
                    f"issue revision {expected_revision}", f"issue revision {row['revision']}"
                )
            updated = issue.model_copy(update={"revision": expected_revision + 1})
            await self._store.execute(
                "UPDATE issues SET status = ?, linked_version_id = ?, linked_revision_id = ?,"
                " revision = ?, assigned_principal_id = ?, resolution_note = ?,"
                " resolved_by = ?, resolved_at = ?, retest_answer_id = ?,"
                " retest_requested_at = ?, source = ?, feedback_id = ?, supplement_verified = ?"
                " WHERE issue_id = ?",
                (
                    updated.status.value,
                    updated.linked_version_id,
                    updated.linked_revision_id,
                    updated.revision,
                    updated.assigned_principal_id,
                    updated.resolution_note,
                    updated.resolved_by,
                    _iso(updated.resolved_at),
                    updated.retest_answer_id,
                    _iso(updated.retest_requested_at),
                    updated.source.value,
                    updated.feedback_id,
                    updated.supplement_verified,
                    issue.issue_id,
                ),
            )
            return updated


def from_effective_selection(value: Any) -> Any:
    from qa_contracts.answers import EffectiveSelection

    if isinstance(value, EffectiveSelection):
        return value
    return value


def sorted_paths(paths: Sequence[str]) -> list[str]:
    return sorted(set(paths))
