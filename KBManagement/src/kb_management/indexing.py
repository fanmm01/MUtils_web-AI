"""Incremental snapshot building and publishing (A1 owns the transaction).

The algorithm ports are supplied by A2 (``ChunkSplitter``, ``KeywordIndexWriter``)
and consumed without importing ``qa_assistant``. Order of operations:

1. compute the change set from a server-verified manifest against the baseline;
2. reuse unchanged revisions (no re-parse, no re-chunk, no re-index);
3. parse only changed files, recording a per-file diagnostic for every failure;
4. write every chunk and revision file into a staging directory and seal it;
5. record the READY snapshot row;
6. only an explicit publish moves the database pointer, with compare-and-swap.

A failure at any step before publish leaves the active version untouched.
"""

from __future__ import annotations

import hashlib
import io
import json
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from qa_contracts.answers import CitationMetadata
from qa_contracts.base import ID, utc_now
from qa_contracts.errors import Conflict, ErrorDetail, NotFound, ResourceGone, ValidationFailed
from qa_contracts.knowledge import (
    ChangeSet,
    Chunk,
    ChunkProfile,
    ConflictDecision,
    ContentKind,
    ForkDocument,
    KeepManual,
    Locator,
    ParsedBlock,
    ParsedDocument,
    QAPair,
    Revision,
    Selection,
    Snapshot,
    SnapshotState,
    SourceManifest,
)
from qa_contracts.operations import JobFileDiagnostic
from qa_contracts.retrieval_text import (
    CONTEXTUAL_KEYWORD_PROFILE,
    indexed_passages,
    passage_search_text,
)

READING_FILE = "reading.json"
#: Sentinel digest when a conflicted path was dropped from ``baseline.files``
#: (for example after ``removed + keep_manual``) and later re-appears on disk.
ABSENT_SOURCE_BASELINE_DIGEST = "absent"


class ChunkSplitterPort(Protocol):
    def split(
        self,
        document: ParsedDocument,
        *,
        kb_id: str,
        version_id: str,
        revision_id: str,
        profile: ChunkProfile,
    ) -> list[Chunk]: ...


class KeywordIndexWriterPort(Protocol):
    async def build(self, chunks: list[Chunk], profile: str) -> str: ...

    async def build_empty(self, kb_id: str, version_id: str, profile: str) -> str: ...


class CitationMetadataWriterPort(Protocol):
    async def build(self, kb_id: ID, labels: dict[str, CitationMetadata]) -> bytes: ...


class ParserPort(Protocol):
    async def parse(
        self, kind: str, stream: object, options: object = ..., *, source_name: str = ...
    ) -> ParsedDocument: ...


@dataclass(slots=True)
class BuildRequest:
    kb_id: str
    #: ``None`` means a whole-base rebuild (documents + QA pairs, no file source).
    source_id: str | None = None
    manifest: SourceManifest | None = None
    #: Server-authorized local paths for the files in this manifest.
    files: Mapping[str, Path] = field(default_factory=dict)
    mode: str = "merge"
    #: A queued import is valid only against its confirmed preview baseline.
    expected_baseline_hash: str | None = None
    #: An explicit conflict resolution; the worker re-validates it in-transaction.
    resolution_id: str | None = None
    decisions: list[ConflictDecision] = field(default_factory=list)
    #: The server-side subject that owns the resolution; never taken from a body.
    principal_id: str | None = None
    #: The published version the resolution observed; a later publish must 409.
    expected_active_version_id: str | None = None
    #: Cooperative cancellation; checked between files and before committing.
    should_cancel: Callable[[], Awaitable[bool]] | None = None


@dataclass(slots=True)
class BuildOutcome:
    snapshot: Snapshot | None
    diagnostics: list[JobFileDiagnostic] = field(default_factory=list)
    parsed_paths: list[str] = field(default_factory=list)
    reused_paths: list[str] = field(default_factory=list)
    failed: bool = False
    cancelled: bool = False
    reason: str = ""


@dataclass(slots=True)
class ValidationReport:
    ok: bool = False
    problems: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ReusePlan:
    reused_paths: list[str] = field(default_factory=list)
    reparsed_paths: list[str] = field(default_factory=list)


class ChangePlanner:
    """Pure diff; a partial or failed scan can never produce removals."""

    @staticmethod
    def diff(
        previous: SourceManifest | None,
        current: SourceManifest,
        mode: str = "merge",
    ) -> ChangeSet:
        previous_entries = (
            {entry.relative_path: entry.digest for entry in previous.files}
            if previous is not None
            else {}
        )
        current_entries = {entry.relative_path: entry.digest for entry in current.files}
        added: list[str] = []
        modified: list[str] = []
        unchanged: list[str] = []
        for path in sorted(current_entries):
            if path not in previous_entries:
                added.append(path)
            elif previous_entries[path] != current_entries[path]:
                modified.append(path)
            else:
                unchanged.append(path)
        removed: set[str] = set()
        if current.scan_status == "succeeded":
            removed.update(set(previous_entries).intersection(current.selection.removed_revisions))
            if mode == "mirror" and current.complete:
                removed.update(set(previous_entries) - set(current_entries))
        return ChangeSet(
            added=added, modified=modified, removed=sorted(removed), unchanged=unchanged,
        )


async def require_explicit_removals(
    content: object, source_id: str, previous: SourceManifest | None, current: SourceManifest,
) -> None:
    if not current.selection.removed_revisions:
        return
    paths = {entry.relative_path for entry in previous.files} if previous else set()
    if (
        current.scan_status != "succeeded"
        or not current.selection.removed_revisions.keys() <= paths
    ):
        raise Conflict("a verified delta against the active source", "deletion baseline changed")
    for path, expected in current.selection.removed_revisions.items():
        document = await content.find_by_path(source_id, path)
        if document is None or document.deleted or document.latest_revision_id != expected:
            raise Conflict(f"source revision {expected}", "document changed before deletion")


class IndexBuilder:
    """Builds a complete, verifiable snapshot from a verified source manifest."""

    def __init__(
        self,
        *,
        knowledge: object,
        sources: object,
        content: object,
        snapshots: object,
        files: object,
        parser: ParserPort,
        splitter: ChunkSplitterPort,
        keyword_writer: KeywordIndexWriterPort,
        chunk_profile: ChunkProfile | None = None,
        keyword_profile: str = "zh-bm25-v1",
        store: object | None = None,
        qa_pairs: object | None = None,
        resolutions: object | None = None,
        citation_metadata_writer: CitationMetadataWriterPort | None = None,
        vector_writer: object | None = None,
        embedder: object | None = None,
        embedding_profile: object | None = None,
        embedding_binding: object | None = None,
        vector_binding_factory: object | None = None,
    ) -> None:
        if chunk_profile is None:
            raise ValidationFailed(
                [
                    ErrorDetail(
                        field="chunk_profile",
                        reason=(
                            "must be chosen explicitly after corpus analysis;"
                            " no implicit default"
                        ),
                    )
                ]
            )
        self._knowledge = knowledge
        self._sources = sources
        self._content = content
        self._snapshots = snapshots
        self._files = files
        self._parser = parser
        self._splitter = splitter
        self._keyword_writer = keyword_writer
        self._store = store
        self._qa_pairs = qa_pairs
        self._resolutions = resolutions
        self._citation_metadata_writer = citation_metadata_writer
        self._vector_writer = vector_writer
        self._embedder = embedder
        self._embedding_profile = embedding_profile
        self._embedding_binding = embedding_binding
        # Called once per build with the resolved profile so the role binding
        # always carries the current persisted model identity, not a startup copy.
        self._vector_binding_factory = vector_binding_factory
        self.chunk_profile = chunk_profile
        self.keyword_profile = keyword_profile

    async def build(self, request: BuildRequest) -> BuildOutcome:
        """Rebuild a snapshot from every repository in the base, not just files.

        A source import supplies ``source_id`` + ``manifest``; a manual rebuild
        passes neither and indexes the whole base (documents plus QA pairs).
        """
        await self._knowledge.get(request.kb_id)
        base = await self._base_snapshot(request.kb_id)
        previous = (
            await self._sources.get_active_manifest(request.source_id)
            if request.source_id is not None else None
        )
        if request.expected_baseline_hash is not None:
            from .imports import baseline_hash

            if baseline_hash(previous) != request.expected_baseline_hash:
                raise Conflict("the previewed source baseline", "baseline changed")
        change = (
            ChangePlanner.diff(previous, request.manifest, request.mode)
            if request.manifest is not None
            else None
        )
        outcome = BuildOutcome(snapshot=None)
        from_source = change is not None
        # Explicit decisions replace the default "conflict means fail" rule for
        # exactly the paths they name; unresolved paths still fail closed.
        decided = {item.relative_path: item for item in request.decisions}
        keep_paths = {
            path for path, item in decided.items() if isinstance(item, KeepManual)
        }
        fork_paths = {
            path for path, item in decided.items() if isinstance(item, ForkDocument)
        }
        # ``use_source`` needs no special handling: the source revision is written
        # and becomes the document's latest revision, so the path behaves exactly
        # like a normal modified file. ``keep_manual`` and ``fork_document`` must
        # not write the source revision over the manual one.

        if await self._cancelled(request):
            outcome.cancelled = True
            outcome.reason = "cancelled before building a snapshot"
            return outcome

        if from_source and base and not (
            change.added or change.modified or change.removed or decided
        ) and not await self._source_has_manual_edits(request, change, decided):
            base_snapshot = await self._snapshots.get(base)
            if not await self._files.verify(base_snapshot.kb_id, base_snapshot.version_id):
                raise Conflict("verified active snapshot", "snapshot files are incomplete")
            outcome.reused_paths = list(change.unchanged)
            outcome.snapshot = base_snapshot
            return outcome

        version_id = f"ver_{uuid.uuid4().hex}"
        handle = await self._files.stage(
            sorted(change.added + change.modified + change.unchanged)
            if from_source else [],
            kb_id=request.kb_id,
            version_id=version_id,
        )
        chunks: list[Chunk] = []
        document_revisions: dict[str, str] = {}
        citation_labels: dict[str, CitationMetadata] = {}
        indexed_files: list[str] = []
        pending_revisions: list[Revision] = []
        expected_revisions: dict[str, str | None] = {}
        reading_entries: dict[str, dict[str, object]] = {}
        try:
            base_chunks = await self._chunks_by_revision(base)
            if from_source:
                await self._index_source_base(
                    request, handle, version_id, base, base_chunks, chunks,
                    document_revisions, citation_labels, outcome, change, keep_paths,
                    reading_entries=reading_entries,
                )
            else:
                await self._index_repository(
                    request, handle, version_id, base, base_chunks, chunks,
                    document_revisions, citation_labels, outcome,
                    reading_entries=reading_entries,
                )
            fork_records: list[tuple[str, Revision]] = []
            reimport_unchanged = (
                {
                    path
                    for path in change.unchanged
                    if path in decided and path not in keep_paths
                }
                if from_source
                else set()
            )
            for path in (
                sorted(set(change.added + change.modified) | reimport_unchanged)
                if from_source
                else []
            ):
                if await self._cancelled(request):
                    await self._files.discard(handle)
                    outcome.cancelled = True
                    outcome.reason = "cancelled before building a snapshot"
                    return outcome
                if path in keep_paths:
                    # The decision keeps the manual bytes; the source revision is
                    # recorded as a baseline fact only, never as document content.
                    continue
                if path in fork_paths:
                    fork_records.append(
                        (path, await self._fork_revision(request, path))
                    )
                parsed, revision = await self._parse_and_record(
                    request, path, outcome
                )
                if parsed is None or revision is None:
                    continue
                new_chunks = self._splitter.split(
                    parsed,
                    kb_id=request.kb_id,
                    version_id=version_id,
                    revision_id=revision.revision_id,
                    profile=self.chunk_profile,
                )
                if not new_chunks:
                    outcome.diagnostics.append(
                        JobFileDiagnostic(
                            relative_path=path, status="failed",
                            message="file produced no indexable content",
                        )
                    )
                    continue
                chunks.extend(new_chunks)
                document_revisions[revision.document_id] = revision.revision_id
                _record_reading(reading_entries, revision, parsed, new_chunks)
                await self._citation_label(
                    request.kb_id,
                    base,
                    revision,
                    (revision.relative_path or revision.document_id).rsplit("/", 1)[-1],
                    citation_labels,
                )
                indexed_files.append(path)
                pending_revisions.append(revision)
                expected_revisions[revision.document_id] = (
                    None if revision.parent_revision_id is None else revision.parent_revision_id
                )
                outcome.parsed_paths.append(path)
                await self._files.write_revision(handle, revision)

            diverged_paths = (
                await self._resolutions.divergences(request.source_id)
                if from_source and request.source_id is not None and self._resolutions is not None
                else {}
            )
            for path in change.unchanged if from_source else []:
                if path in keep_paths or path in reimport_unchanged:
                    continue
                if await self._cancelled(request):
                    await self._files.discard(handle)
                    outcome.cancelled = True
                    outcome.reason = "cancelled before building a snapshot"
                    return outcome
                document = await self._content.find_by_path(request.source_id, path)
                if document is None:
                    outcome.diagnostics.append(
                        JobFileDiagnostic(
                            relative_path=path,
                            status="failed",
                            message="unchanged file has no stored document",
                        )
                    )
                    continue
                revision = await self._content.latest_revision(document.document_id)
                reused = _rebased_chunks(
                    base_chunks.get(revision.revision_id), version_id
                )
                if reused is None:
                    divergence = diverged_paths.get(path)
                    if (
                        divergence is not None
                        and divergence.get("manual_revision_id") == revision.revision_id
                    ):
                        parsed = _stored_document(revision)
                    else:
                        parsed = await self._reparse(request, path, outcome)
                    if parsed is None:
                        continue
                    reused = self._splitter.split(
                        parsed,
                        kb_id=request.kb_id,
                        version_id=version_id,
                        revision_id=revision.revision_id,
                        profile=self.chunk_profile,
                    )
                    _record_reading(reading_entries, revision, parsed, reused)
                    outcome.parsed_paths.append(path)
                if not reused:
                    outcome.diagnostics.append(
                        JobFileDiagnostic(
                            relative_path=path, status="failed",
                            message="file produced no indexable content",
                        )
                    )
                    continue
                document_revisions[document.document_id] = revision.revision_id
                await self._citation_label(
                    request.kb_id, base, revision, document.title, citation_labels
                )
                indexed_files.append(path)
                outcome.reused_paths.append(path)
                await self._files.write_revision(handle, revision)
                chunks.extend(reused)

            for path in change.removed if from_source else []:
                if path in keep_paths:
                    continue
                if path in fork_paths:
                    fork_records.append(
                        (path, await self._fork_revision(request, path))
                    )
                document = await self._content.find_by_path(request.source_id, path)
                if document is not None:
                    document_revisions.pop(document.document_id, None)

            for path, fork in fork_records:
                if await self._cancelled(request):
                    await self._files.discard(handle)
                    outcome.cancelled = True
                    outcome.reason = "cancelled before building a snapshot"
                    return outcome
                fork_parsed = _stored_document(fork)
                fork_chunks = self._splitter.split(
                    fork_parsed,
                    kb_id=request.kb_id,
                    version_id=version_id,
                    revision_id=fork.revision_id,
                    profile=self.chunk_profile,
                )
                if not fork_chunks:
                    outcome.diagnostics.append(
                        JobFileDiagnostic(
                            relative_path=f"{path} (forked copy)", status="failed",
                            message="forked document has no indexable content",
                        )
                    )
                    continue
                chunks.extend(fork_chunks)
                document_revisions[fork.document_id] = fork.revision_id
                _record_reading(reading_entries, fork, fork_parsed, fork_chunks)
                await self._citation_label(
                    request.kb_id,
                    base,
                    fork,
                    f"manual copy {fork.document_id}",
                    citation_labels,
                )
                await self._files.write_revision(handle, fork)

            if any(item.status == "failed" for item in outcome.diagnostics):
                await self._files.discard(handle)
                outcome.failed = True
                outcome.reason = "one or more source files failed to index"
                return outcome

            empty_after_delete = (
                not chunks
                and not document_revisions
                and not any(item.status == "failed" for item in outcome.diagnostics)
                and await self._can_publish_empty(request, base, change)
            )
            if not chunks and not empty_after_delete:
                await self._files.discard(handle)
                outcome.failed = True
                outcome.reason = "no indexable content in the selected scope"
                return outcome

            await self._files.append_chunks(handle, chunks)
            if base and hasattr(self._files, "read_sealed_file"):
                try:
                    old_reading = json.loads(await self._files.read_sealed_file(
                        request.kb_id, base, READING_FILE,
                    ))
                except (NotFound, ResourceGone, ValueError):
                    old_reading = {}
                if isinstance(old_reading, dict):
                    for revision_id in document_revisions.values():
                        if revision_id in old_reading and revision_id not in reading_entries:
                            reading_entries[revision_id] = old_reading[revision_id]
            if reading_entries:
                import json as _json

                await self._files.write_sealed_file(
                    handle,
                    READING_FILE,
                    _json.dumps(
                        reading_entries, ensure_ascii=False, sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8"),
                )
            if self._citation_metadata_writer is not None:
                await self._populate_citation_labels(
                    request.kb_id, base, document_revisions, citation_labels
                )
                if set(citation_labels) != set(document_revisions.values()):
                    await self._files.discard(handle)
                    raise ValidationFailed(
                        [
                            ErrorDetail(
                                field="citation_metadata",
                                reason="labels do not cover revisions",
                            )
                        ]
                    )
                citation_metadata = await self._citation_metadata_writer.build(
                    request.kb_id, citation_labels
                )
                await self._files.write_sealed_file(
                    handle, "citation-metadata.json", citation_metadata
                )
            if await self._cancelled(request):
                # Last safe point: nothing has been sealed or committed yet.
                await self._files.discard(handle)
                outcome.cancelled = True
                outcome.reason = "cancelled before sealing the snapshot"
                return outcome
            index_ref = (
                await self._keyword_writer.build_empty(
                    request.kb_id, version_id, self.keyword_profile
                )
                if empty_after_delete
                else await self._keyword_writer.build(chunks, self.keyword_profile)
            )
            if await self._cancelled(request):
                # The keyword build can be slow; a cancel that arrived while it
                # ran must still leave the database and the source baseline
                # untouched, otherwise the next import would reuse a revision
                # that no active snapshot contains and lose the change.
                await self._files.discard(handle)
                outcome.cancelled = True
                outcome.reason = "cancelled while building the keyword index"
                return outcome
            snapshot = Snapshot(
                version_id=version_id,
                kb_id=request.kb_id,
                parent_version_id=base,
                state=SnapshotState.READY,
                # ``indexed_file_ids`` lists source-relative paths only; a
                # whole-base rebuild records its content in ``document_revisions``.
                indexed_file_ids=sorted(indexed_files),
                document_revisions=document_revisions,
                keyword_profile=self.keyword_profile,
                keyword_index_ref=index_ref,
                vector_index="absent",
                created_at=utc_now(),
            )
            if self._vector_writer is not None:
                profile, binding = self._embedding_profile, self._embedding_binding
                if self._vector_binding_factory is not None:
                    profile, binding = await self._vector_binding_factory()
                if self._embedder is None or profile is None or binding is None:
                    raise ValidationFailed(
                        [
                            ErrorDetail(
                                field="vector_index",
                                reason="vector writer requires embedder, profile and binding",
                            )
                        ]
                    )
                passages = chunks
                if self.keyword_profile == CONTEXTUAL_KEYWORD_PROFILE:
                    passages = indexed_passages(chunks)
                    texts = [passage_search_text(chunk) for chunk in passages]
                else:
                    texts = [chunk.text for chunk in passages]
                partial = getattr(self._embedder, "embed_partial", None)
                if partial is None:
                    vectors = await self._embedder.embed(
                        texts,
                        profile,
                        binding,
                    )
                    unembeddable: list[int] = []
                else:
                    vectors, unembeddable = await partial(
                        texts,
                        profile,
                        binding,
                    )
                if len(vectors) + len(unembeddable) != len(passages):
                    raise ValidationFailed(
                        [
                            ErrorDetail(
                                field="vector_index",
                                reason="embedder returned a different row count",
                            )
                        ]
                    )
                if unembeddable:
                    # The runtime cannot embed these exact texts (local
                    # runtimes reject a non-finite vector for some inputs). Keep
                    # them keyword-searchable and say so; failing the whole
                    # snapshot would block an entire corpus for a few chunks.
                    dropped = set(unembeddable)
                    by_revision: dict[str, int] = {}
                    for index in sorted(dropped):
                        by_revision[passages[index].revision_id] = (
                            by_revision.get(passages[index].revision_id, 0) + 1
                        )
                    document_by_revision = {
                        revision_id: document_id
                        for document_id, revision_id in document_revisions.items()
                    }
                    for revision_id, count in sorted(by_revision.items()):
                        path = document_by_revision.get(revision_id, revision_id)
                        outcome.diagnostics.append(
                            JobFileDiagnostic(
                                relative_path=path,
                                status="skipped",
                                message=(
                                    f"{count} chunk(s) have no vector because the"
                                    " embedding runtime rejected them; keyword"
                                    " search still covers this text"
                                ),
                            )
                        )
                    kept = [
                        chunk
                        for index, chunk in enumerate(passages)
                        if index not in dropped
                    ]
                else:
                    kept = passages
                if not kept:
                    # Every input was isolated as unembeddable. Building an
                    # empty VectorIndexBatch is invalid (the port requires one
                    # row per chunk) and would abort the whole import; keep the
                    # keyword index and record an explicit vector-absent
                    # snapshot instead. Systemic failures still propagate above.
                    outcome.diagnostics.append(
                        JobFileDiagnostic(
                            relative_path="snapshot",
                            status="skipped",
                            message=(
                                "no chunk could be embedded; the snapshot keeps"
                                " keyword search only (vector index absent)"
                            ),
                        )
                    )
                    snapshot = snapshot.model_copy(
                        update={
                            "vector_index": "absent",
                            "vector_index_ref": None,
                            "embedding_profile": None,
                            "embedding_fingerprint": None,
                        }
                    )
                else:
                    from qa_contracts.ports import VectorIndexBatch, VectorIndexRow

                    vector_ref = await self._vector_writer.build(
                        VectorIndexBatch(
                            kb_id=request.kb_id,
                            version_id=version_id,
                            profile=profile,
                            rows=[
                                VectorIndexRow(
                                    kb_id=chunk.kb_id,
                                    version_id=chunk.version_id,
                                    vector=vector,
                                    chunk_id=chunk.chunk_id,
                                    revision_id=chunk.revision_id,
                                    content_hash=chunk.content_hash,
                                )
                                for chunk, vector in zip(kept, vectors, strict=True)
                            ],
                        )
                    )
                    snapshot = snapshot.model_copy(
                        update={
                            "vector_index": "present",
                            "vector_index_ref": vector_ref,
                            "embedding_profile": profile.profile_key,
                            "embedding_fingerprint": profile,
                        }
                    )
            report = self.validate(snapshot)
            if not report.ok:
                await self._files.discard(handle)
                outcome.failed = True
                outcome.reason = "; ".join(report.problems)
                return outcome
            if await self._cancelled(request):
                await self._files.discard(handle)
                outcome.cancelled = True
                outcome.reason = "cancelled before sealing the snapshot"
                return outcome
            await self._files.seal(handle, kb_id=request.kb_id, version_id=version_id)
            # Destructive bookkeeping happens only after the files are sealed:
            # a failure above leaves documents and the baseline untouched.
            committed = await self._commit(
                snapshot,
                request,
                [path for path in change.removed if path not in keep_paths]
                if change is not None
                else [],
                indexed_files,
                pending_revisions,
                expected_revisions,
                change,
                [revision for _path, revision in fork_records],
            )
            if not committed:
                # Cancelled inside the transaction: nothing was written. The
                # sealed directory is unreferenced; a later cleanup may remove it.
                outcome.cancelled = True
                outcome.reason = "cancelled before committing the snapshot"
                return outcome
            outcome.snapshot = snapshot
            return outcome
        except BaseException:
            await self._files.discard(handle)
            raise

    async def _can_publish_empty(
        self, request: BuildRequest, base: str | None, change: ChangeSet | None
    ) -> bool:
        if base is None:
            return False
        previous = await self._snapshots.get(base)
        if not previous.document_revisions:
            return False
        if change is not None:
            return (
                request.manifest is not None
                and (
                    (request.mode == "mirror" and request.manifest.complete)
                    or bool(request.manifest.selection.removed_revisions)
                )
                and request.manifest.scan_status == "succeeded"
                and bool(change.removed)
                and not change.added
                and not change.modified
            )
        # Manual deletion is recorded in the content repositories before the
        # rebuild; an empty active set with a nonempty base is intentional.
        return not await self._content.list_active_documents(request.kb_id) and (
            self._qa_pairs is None or not await self._qa_pairs.list_active(request.kb_id)
        )

    async def _source_has_manual_edits(
        self,
        request: BuildRequest,
        change: ChangeSet,
        decided: dict[str, ConflictDecision] | None = None,
    ) -> bool:
        decided = decided or {}
        if request.source_id is None:
            return False
        divergences = (
            await self._resolutions.divergences(request.source_id)
            if self._resolutions is not None
            else {}
        )
        if not await self._sources.has_baseline(request.source_id) and not divergences:
            return False
        active_manifest = await self._sources.get_active_manifest(request.source_id)
        if active_manifest is None and not divergences:
            return False
        imported = (
            {entry.relative_path for entry in active_manifest.files}
            if active_manifest is not None
            else set()
        )
        revisions = await self._sources.get_baseline_revisions(request.source_id)
        active_version = await self._sources.active_baseline_version(request.source_id)
        active_revisions = (
            await self._sources.get_baseline_revisions(request.source_id, active_version)
            if active_version is not None
            else {}
        )
        incoming = {
            entry.relative_path: entry.digest
            for entry in (request.manifest.files if request.manifest else [])
        }
        paths = set(change.added + change.unchanged + change.modified + change.removed)
        for path in sorted(paths):
            if path in decided:
                # The operator supplied an explicit decision for this path; its
                # revision bindings are re-verified in ``_commit`` instead.
                continue
            in_baseline = path in imported
            document = await self._content.find_by_path(request.source_id, path)
            if not in_baseline and (document is None or document.deleted):
                continue
            divergence = divergences.get(path)
            if (
                document is not None
                and not document.deleted
                and divergence is not None
                and divergence.get("source_digest") == incoming.get(path)
                and divergence.get("manual_revision_id") == document.latest_revision_id
            ):
                # An acknowledged keep_manual divergence: the manual revision is
                # intentional for exactly these source bytes, not a new edit.
                continue
            if in_baseline and (document is None or document.deleted):
                return True
            if (
                document is not None
                and not document.deleted
                and revisions.get(path) != document.latest_revision_id
                and active_revisions.get(path) != document.latest_revision_id
                and not await self._sources.is_import_revision(
                    request.source_id, path, document.latest_revision_id
                )
            ):
                return True
        return False

    async def _commit(
        self,
        snapshot: Snapshot,
        request: BuildRequest,
        removed: list[str],
        indexed_files: list[str],
        pending_revisions: list[Revision],
        expected_revisions: dict[str, str | None],
        change: ChangeSet | None,
        forks: list[Revision] | None = None,
    ) -> bool:
        """Write snapshot + baseline atomically; return False if cancelled first."""
        forks = forks or []
        decided = {item.relative_path: item for item in request.decisions}
        keep_paths = {
            path for path, item in decided.items() if isinstance(item, KeepManual)
        }
        async with self._transaction():
            if await self._cancelled(request):
                return False
            if request.source_id is not None and request.manifest is not None:
                previous = await self._sources.get_active_manifest(request.source_id)
                current = ChangePlanner.diff(previous, request.manifest, request.mode)
                await require_explicit_removals(
                    self._content, request.source_id, previous, request.manifest
                )
                if current != change:
                    raise Conflict("the previewed source baseline", "the baseline changed")
                if await self._source_has_manual_edits(request, current, decided):
                    raise Conflict(
                        "unchanged source document revisions",
                        "manual edits conflict with this import; resolve before applying",
                    )
                if request.decisions:
                    await self._require_decisions_still_current(request, previous)
                if snapshot.parent_version_id != (
                    await self._knowledge.get(request.kb_id)
                ).active_version_id:
                    raise Conflict(
                        "the active version at build start", "the active version changed"
                    )
                if request.decisions and snapshot.parent_version_id != (
                    request.expected_active_version_id
                ):
                    # The resolution pinned the published version it observed. A
                    # publish between resolve/apply and the worker commit makes
                    # that evidence stale, even if the job's own start happened
                    # after the newer publish.
                    raise Conflict(
                        f"the resolved active version {request.expected_active_version_id}",
                        f"active version {snapshot.parent_version_id}",
                    )
                if request.expected_baseline_hash is not None:
                    from .imports import baseline_hash

                    if baseline_hash(previous) != request.expected_baseline_hash:
                        raise Conflict("the previewed source baseline", "baseline changed")
            # fork_document: the manual text becomes a standalone document; the
            # source path below then receives the source revision normally.
            for fork in forks:
                await self._content.append_revision(
                    fork.document_id,
                    fork,
                    None,
                    kb_id=request.kb_id,
                    title=f"manual copy {fork.document_id}",
                )
            for revision in pending_revisions:
                expected = expected_revisions[revision.document_id]
                document = await self._content.find_by_path(
                    revision.source_id, revision.relative_path
                )
                if expected is None:
                    if document is not None:
                        raise Conflict(
                            f"new source document at {revision.relative_path}",
                            f"existing document {document.document_id}",
                        )
                elif document is None or document.document_id != revision.document_id:
                    raise Conflict(
                        f"source document {revision.document_id} at {revision.relative_path}",
                        "document changed before commit",
                    )
                await self._content.append_revision(
                    revision.document_id,
                    revision,
                    expected,
                    kb_id=request.kb_id,
                    title=(revision.relative_path or revision.document_id).rsplit("/", 1)[-1],
                )
            for path in removed:
                if path in keep_paths:
                    continue
                document = await self._content.find_by_path(request.source_id, path)
                if document is not None:
                    expected = request.manifest.selection.removed_revisions.get(path)
                    await self._content.mark_deleted(document.document_id, expected)
            await self._snapshots.save(snapshot)
            if request.source_id is not None and request.manifest is not None:
                baseline = _baseline_for(
                    request.manifest, indexed_files, previous, request.mode,
                    acknowledged_paths=keep_paths,
                )
                written_source_paths = {
                    revision.relative_path
                    for revision in pending_revisions
                    if revision.relative_path is not None
                }
                resolved_away = (
                    (decided.keys() - keep_paths)
                    | written_source_paths
                    | set(removed)
                )
                revision_overrides: dict[str, str] = {}
                if self._resolutions is not None:
                    existing_divergences = await self._resolutions.divergences(request.source_id)
                    if existing_divergences:
                        prior_revisions = await self._sources.get_baseline_revisions(
                            request.source_id
                        )
                        for path in existing_divergences:
                            if path in resolved_away:
                                continue
                            if path in prior_revisions:
                                revision_overrides[path] = prior_revisions[path]
                for path in keep_paths:
                    if isinstance(decided[path], KeepManual):
                        revision_overrides[path] = decided[path].source_baseline_revision_id
                await self._sources.save_manifest(
                    request.source_id,
                    snapshot.version_id,
                    baseline,
                    revision_overrides=revision_overrides,
                )
                await self._record_decisions(
                    request, decided, keep_paths, cleared_paths=resolved_away
                )
            for source in await self._sources.list(request.kb_id):
                if source.source_id == request.source_id:
                    continue
                if await self._sources.has_baseline(source.source_id):
                    inherited = await self._sources.get_current_manifest(source.source_id)
                    await self._sources.record_version_manifest(
                        source.source_id, snapshot.version_id, inherited
                    )
        return True

    async def _require_decisions_still_current(
        self, request: BuildRequest, previous: SourceManifest | None
    ) -> None:
        """Re-check every decision binding inside the write transaction.

        A decision that was valid at resolve/apply time can be stale by the time
        the worker commits (a manual edit, another import, a rollback). Comparing
        against live rows here is the last line of defence before any write.
        """
        assert request.source_id is not None
        incoming = {
            entry.relative_path: entry.digest
            for entry in (request.manifest.files if request.manifest else [])
        }
        imported = (
            {entry.relative_path: entry.digest for entry in previous.files}
            if previous is not None else {}
        )
        revisions = await self._sources.get_baseline_revisions(request.source_id)
        active_version = await self._sources.active_baseline_version(request.source_id)
        active_revisions = (
            await self._sources.get_baseline_revisions(request.source_id, active_version)
            if active_version is not None
            else {}
        )
        for decision in request.decisions:
            document = await self._content.find_by_path(
                request.source_id, decision.relative_path
            )
            if document is None or document.deleted:
                raise Conflict(
                    f"a manual document at {decision.relative_path}",
                    "the document was removed or replaced",
                )
            latest = await self._content.latest_revision(document.document_id)
            baseline_revision = (
                revisions.get(decision.relative_path)
                or active_revisions.get(decision.relative_path)
            )
            baseline_digest = imported.get(
                decision.relative_path, ABSENT_SOURCE_BASELINE_DIGEST
            )
            if (
                document.document_id != decision.document_id
                or latest.revision_id != decision.manual_revision_id
                or baseline_revision != decision.source_baseline_revision_id
                or baseline_digest != decision.source_baseline_digest
                or incoming.get(decision.relative_path) != decision.incoming_source_digest
            ):
                raise Conflict(
                    f"the resolved conflict on {decision.relative_path}",
                    "manual or source state changed after resolution",
                )

    async def _record_decisions(
        self,
        request: BuildRequest,
        decided: dict[str, ConflictDecision],
        keep_paths: set[str],
        *,
        cleared_paths: set[str] | None = None,
    ) -> None:
        """Persist the durable effect of each decision (not just its revision)."""
        if not decided and not cleared_paths:
            return
        assert request.source_id is not None
        for path in keep_paths:
            document = await self._content.find_by_path(request.source_id, path)
            if document is None:
                continue
            if self._resolutions is not None:
                document_detail = await self._content.latest_revision(document.document_id)
                decision = decided[path]
                await self._resolutions.save_divergence(
                    resolution_id=request.resolution_id or "",
                    kb_id=request.kb_id,
                    source_id=request.source_id,
                    relative_path=path,
                    document_id=document.document_id,
                    source_digest=decision.incoming_source_digest,
                    manual_revision_id=document_detail.revision_id,
                )
        # use_source, fork_document, and clean source imports restore source
        # ownership of the path and clear any stale divergence.
        if self._resolutions is not None:
            to_clear = (decided.keys() - keep_paths) | (
                (cleared_paths or set()) - keep_paths
            )
            for path in sorted(to_clear):
                await self._resolutions.clear_divergence(request.source_id, path)

    async def _fork_revision(self, request: BuildRequest, path: str) -> Revision:
        """Create the standalone manual copy that ``fork_document`` promises.

        The fork keeps the manual text and its locator mapping but drops the
        source identity, so future source imports can never match it again. The
        server allocates the ID; a client cannot choose the fork target.
        """
        assert request.source_id is not None
        manual = await self._content.find_by_path(request.source_id, path)
        if manual is None:
            raise Conflict(f"a manual document at {path}", "no current document exists")
        source = await self._content.latest_revision(manual.document_id)
        return Revision(
            revision_id=f"rev_{uuid.uuid4().hex}",
            document_id=f"doc_{uuid.uuid4().hex}",
            parent_revision_id=None,
            content_kind=ContentKind.DOCUMENT,
            source_id=None,
            relative_path=None,
            normalized_text=source.normalized_text,
            diagnostics=list(source.diagnostics),
        )

    async def _index_source_base(
        self,
        request: BuildRequest,
        handle: ID,
        version_id: ID,
        base_version: str | None,
        base_chunks: dict[str, list[Chunk]],
        chunks: list[Chunk],
        document_revisions: dict[str, str],
        citation_labels: dict[str, CitationMetadata],
        outcome: BuildOutcome,
        change: ChangeSet,
        keep_paths: set[str] | None = None,
        *,
        reading_entries: dict[str, dict[str, object]] | None = None,
    ) -> None:
        """Carry forward KB content outside the source delta being rebuilt.

        ``keep_manual`` paths stay owned by their manual revision and are carried
        forward untouched even though the source path is in the change set.
        """
        reading_entries = reading_entries if reading_entries is not None else {}
        keep_paths = keep_paths or set()
        replaced_paths = set(change.added + change.modified + change.removed + change.unchanged)
        for document in await self._content.list_active_documents(request.kb_id):
            if await self._cancelled(request):
                return
            if document.content_kind != ContentKind.DOCUMENT:
                continue
            revision = await self._content.latest_revision(document.document_id)
            same_source = revision.source_id == request.source_id
            if (
                same_source
                and revision.relative_path in replaced_paths
                and revision.relative_path not in keep_paths
            ):
                continue
            reused = _rebased_chunks(base_chunks.get(revision.revision_id), version_id)
            if reused is None:
                parsed = _stored_document(revision)
                reused = self._splitter.split(
                    parsed,
                    kb_id=request.kb_id,
                    version_id=version_id,
                    revision_id=revision.revision_id,
                    profile=self.chunk_profile,
                )
                _record_reading(reading_entries, revision, parsed, reused)
                outcome.parsed_paths.append(document.document_id)
            if not reused:
                outcome.diagnostics.append(
                    JobFileDiagnostic(
                        relative_path=revision.relative_path or document.document_id,
                        status="failed", message="document has no indexable content",
                    )
                )
                continue
            document_revisions[document.document_id] = revision.revision_id
            await self._citation_label(
                request.kb_id, base_version, revision, document.title, citation_labels
            )
            await self._files.write_revision(handle, revision)
            chunks.extend(reused)
        if self._qa_pairs is None:
            return
        for pair in await self._qa_pairs.list_active(request.kb_id):
            if await self._cancelled(request):
                return
            revision = await self._content.latest_revision(pair.qa_id)
            reused = _rebased_chunks(base_chunks.get(revision.revision_id), version_id)
            if reused is None:
                reused = self._splitter.split(
                    _qa_document(pair),
                    kb_id=request.kb_id,
                    version_id=version_id,
                    revision_id=revision.revision_id,
                    profile=self.chunk_profile,
                )
                outcome.parsed_paths.append(pair.qa_id)
            if not reused:
                outcome.diagnostics.append(
                    JobFileDiagnostic(
                        relative_path=pair.qa_id, status="failed",
                        message="QA pair has no indexable content",
                    )
                )
                continue
            document_revisions[pair.qa_id] = revision.revision_id
            await self._citation_label(
                request.kb_id, base_version, revision, pair.question, citation_labels
            )
            await self._files.write_revision(handle, revision)
            chunks.extend(reused)

    async def _index_repository(
        self,
        request: BuildRequest,
        handle: ID,
        version_id: ID,
        base_version: str | None,
        base_chunks: dict[str, list[Chunk]],
        chunks: list[Chunk],
        document_revisions: dict[str, str],
        citation_labels: dict[str, CitationMetadata],
        outcome: BuildOutcome,
        *,
        excluded_source_paths: set[str] | None = None,
        excluded_source_id: str | None = None,
        reading_entries: dict[str, dict[str, object]] | None = None,
    ) -> None:
        """Index live KB records, optionally excluding source paths being changed."""
        reading_entries = reading_entries if reading_entries is not None else {}
        excluded_source_paths = excluded_source_paths or set()
        documents = [
            document
            for document in await self._content.list_active_documents(request.kb_id)
            if document.content_kind == ContentKind.DOCUMENT
        ]
        for document in documents:
            if await self._cancelled(request):
                return
            revision = await self._content.latest_revision(document.document_id)
            if (
                excluded_source_id is not None
                and revision.source_id == excluded_source_id
                and revision.relative_path in excluded_source_paths
            ):
                continue
            reused = _rebased_chunks(base_chunks.get(revision.revision_id), version_id)
            if reused is None:
                parsed = _stored_document(revision)
                reused = self._splitter.split(
                    parsed,
                    kb_id=request.kb_id,
                    version_id=version_id,
                    revision_id=revision.revision_id,
                    profile=self.chunk_profile,
                )
                _record_reading(reading_entries, revision, parsed, reused)
                outcome.parsed_paths.append(document.document_id)
            if not reused:
                outcome.diagnostics.append(
                    JobFileDiagnostic(
                        relative_path=revision.relative_path or document.document_id,
                        status="failed", message="document has no indexable content",
                    )
                )
                continue
            document_revisions[document.document_id] = revision.revision_id
            await self._citation_label(
                request.kb_id, base_version, revision, document.title, citation_labels
            )
            await self._files.write_revision(handle, revision)
            chunks.extend(reused)
        if self._qa_pairs is None:
            return
        for pair in await self._qa_pairs.list_active(request.kb_id):
            if await self._cancelled(request):
                return
            revision = await self._content.latest_revision(pair.qa_id)
            reused = _rebased_chunks(base_chunks.get(revision.revision_id), version_id)
            if reused is None:
                parsed = _qa_document(pair)
                reused = self._splitter.split(
                    parsed,
                    kb_id=request.kb_id,
                    version_id=version_id,
                    revision_id=revision.revision_id,
                    profile=self.chunk_profile,
                )
                outcome.parsed_paths.append(pair.qa_id)
            if not reused:
                outcome.diagnostics.append(
                    JobFileDiagnostic(
                        relative_path=pair.qa_id, status="failed",
                        message="QA pair has no indexable content",
                    )
                )
                continue
            document_revisions[pair.qa_id] = revision.revision_id
            await self._citation_label(
                request.kb_id, base_version, revision, pair.question, citation_labels
            )
            await self._files.write_revision(handle, revision)
            chunks.extend(reused)

    async def _citation_label(
        self,
        kb_id: ID,
        base_version: str | None,
        revision: Revision,
        title: str,
        labels: dict[str, CitationMetadata],
    ) -> None:
        if base_version and hasattr(self._files, "read_sealed_file"):
            try:
                raw = await self._files.read_sealed_file(
                    kb_id, base_version, "citation-metadata.json"
                )
                previous = __import__("json").loads(raw.decode("utf-8"))
                entry = previous.get(revision.revision_id) if isinstance(previous, dict) else None
                if isinstance(entry, dict):
                    metadata = CitationMetadata.model_validate(entry)
                    if metadata.revision_digest == revision.digest():
                        labels[revision.revision_id] = metadata
                        return
            except (NotFound, ResourceGone, ValueError):
                pass
        labels[revision.revision_id] = CitationMetadata(
            revision_id=revision.revision_id,
            revision_digest=revision.digest(),
            kb_name=(await self._knowledge.get(kb_id)).name,
            document_title=title or revision.document_id,
        )

    async def _populate_citation_labels(
        self,
        kb_id: ID,
        base_version: str | None,
        document_revisions: dict[str, str],
        labels: dict[str, CitationMetadata],
    ) -> None:
        previous: dict[str, object] = {}
        if base_version and hasattr(self._files, "read_sealed_file"):
            try:
                raw = await self._files.read_sealed_file(
                    kb_id, base_version, "citation-metadata.json"
                )
                import json

                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    previous = parsed
            except (NotFound, ResourceGone, ValueError):
                previous = {}
        kb = await self._knowledge.get(kb_id)
        for document_id, revision_id in document_revisions.items():
            if revision_id in labels:
                continue
            revision = await self._content.latest_revision(document_id)
            old = previous.get(revision_id)
            if isinstance(old, dict):
                metadata = CitationMetadata.model_validate(old)
                if (
                    metadata.revision_id == revision_id
                    and metadata.revision_digest == revision.digest()
                ):
                    labels[revision_id] = metadata
                    continue
            document = await self._content.find(document_id)
            if document is not None:
                title = document.title
            elif self._qa_pairs is not None:
                pair = await self._qa_pairs.find(document_id)
                title = pair.question if pair is not None else document_id
            else:
                title = document_id
            labels[revision_id] = CitationMetadata(
                revision_id=revision_id,
                revision_digest=revision.digest(),
                kb_name=kb.name,
                document_title=title or document_id,
            )

    def _transaction(self):  # type: ignore[no-untyped-def]
        if self._store is None:
            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def _noop():
                yield None

            return _noop()
        return self._store.transaction()

    async def _cancelled(self, request: BuildRequest) -> bool:
        return request.should_cancel is not None and await request.should_cancel()

    async def _parse_and_record(
        self, request: BuildRequest, path: str, outcome: BuildOutcome
    ) -> tuple[ParsedDocument | None, Revision | None]:
        parsed = await self._reparse(request, path, outcome)
        if parsed is None:
            return None, None
        document = await self._content.find_by_path(request.source_id, path)
        revision = Revision(
            revision_id=f"rev_{uuid.uuid4().hex}",
            document_id=document.document_id if document else f"doc_{uuid.uuid4().hex}",
            parent_revision_id=document.latest_revision_id if document else None,
            content_kind=ContentKind.DOCUMENT,
            source_id=request.source_id,
            relative_path=path,
            normalized_text="\n\n".join(block.text for block in parsed.blocks),
            diagnostics=list(parsed.diagnostics),
        )
        return parsed, revision

    async def _reparse(
        self, request: BuildRequest, path: str, outcome: BuildOutcome
    ) -> ParsedDocument | None:
        from .parsers import ParseFailure, ParseOptions, detect_kind

        kind = detect_kind(path)
        if kind is None:
            outcome.diagnostics.append(
                JobFileDiagnostic(
                    relative_path=path, status="skipped", message="unsupported file type"
                )
            )
            return None
        local = request.files.get(path)
        if local is None or not Path(local).is_file():
            outcome.diagnostics.append(
                JobFileDiagnostic(
                    relative_path=path, status="failed", message="file bytes are unavailable"
                )
            )
            return None
        try:
            file_path = Path(local)
            default_options = getattr(self._parser, "_default_options", None) or getattr(
                self._parser, "default_options", None
            )
            max_bytes = getattr(default_options, "max_bytes", None)
            if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
                max_bytes = ParseOptions().max_bytes
            expected = None
            if request.manifest is not None:
                expected = next(
                    (entry for entry in request.manifest.files if entry.relative_path == path),
                    None,
                )
                if expected is None:
                    raise Conflict("manifest file", "file was not in the confirmed scan")
            actual_size = file_path.stat().st_size
            if expected is not None and actual_size != expected.size:
                raise Conflict(
                    "confirmed file bytes", "file changed after import confirmation"
                )
            if actual_size > max_bytes:
                raise ParseFailure(
                    "FILE_TOO_LARGE",
                    f"file exceeds maximum size of {max_bytes} bytes",
                )
            read_limit = min(max_bytes, expected.size) if expected is not None else max_bytes
            buf = bytearray()
            with file_path.open("rb") as stream:
                while len(buf) <= read_limit:
                    chunk = stream.read(min(1024 * 1024, read_limit + 1 - len(buf)))
                    if not chunk:
                        break
                    buf.extend(chunk)
            data = bytes(buf)
            if expected is not None:
                if (
                    len(data) != expected.size
                    or hashlib.sha256(data).hexdigest() != expected.digest
                ):
                    raise Conflict(
                        "confirmed file bytes", "file changed after import confirmation"
                    )
            if len(data) > max_bytes:
                raise ParseFailure(
                    "FILE_TOO_LARGE",
                    f"file exceeds maximum size of {max_bytes} bytes",
                )
            return await self._parser.parse(kind, io.BytesIO(data), source_name=path)
        except ParseFailure as failure:
            outcome.diagnostics.append(
                JobFileDiagnostic(
                    relative_path=path,
                    status="failed",
                    message=f"{failure.code}: {failure.message}",
                )
            )
            return None

    async def _base_snapshot(self, kb_id: str) -> str | None:
        kb = await self._knowledge.get(kb_id)
        return kb.active_version_id

    async def _chunks_by_revision(
        self, version_id: str | None
    ) -> dict[str, list[Chunk]]:
        if not version_id:
            return {}
        snapshot = await self._snapshots.get(version_id)
        try:
            chunks = await self._files.load_all_chunks(
                snapshot.kb_id, snapshot.version_id
            )
        except Exception:
            return {}
        grouped: dict[str, list[Chunk]] = {}
        for chunk in chunks:
            grouped.setdefault(chunk.revision_id, []).append(chunk)
        return grouped

    def reuse_unchanged(self, change: ChangeSet, base: str | None) -> ReusePlan:
        del base
        return ReusePlan(
            reused_paths=list(change.unchanged),
            reparsed_paths=list(change.added + change.modified),
        )

    def validate(self, staged: Snapshot) -> ValidationReport:
        report = ValidationReport()
        if not staged.keyword_profile or not staged.keyword_index_ref:
            report.problems.append("ready snapshot requires a keyword index and profile")
        if len(set(staged.document_revisions.values())) != len(
            staged.document_revisions
        ):
            report.problems.append("one revision is mapped to several documents")
        if not staged.document_revisions and staged.parent_version_id is None:
            report.problems.append("initial snapshot cannot be empty")
        report.ok = not report.problems
        return report


class SnapshotPublisher:
    """Compare-and-swap active pointer; failures leave the old version serving."""

    def __init__(
        self, *, knowledge: object, snapshots: object, files: object,
        sources: object | None = None, store: object | None = None,
    ) -> None:
        self._knowledge = knowledge
        self._snapshots = snapshots
        self._files = files
        self._sources = sources
        self._store = store

    async def publish(self, version_id: str, expected_active: str | None) -> Snapshot:
        snapshot = await self._snapshots.get(version_id)
        if snapshot.state not in {
            SnapshotState.READY,
            SnapshotState.PUBLISHED,
        }:
            raise Conflict("ready version", f"state {snapshot.state.value}")
        if not await self._files.verify(snapshot.kb_id, snapshot.version_id):
            raise Conflict("verified snapshot files", "incomplete or corrupt snapshot")
        if self._sources is not None and self._store is not None:
            async with self._store.transaction():
                swapped = await self._snapshots.compare_and_swap_active(
                    snapshot.kb_id, expected_active, version_id
                )
                if not swapped:
                    current = await self._knowledge.get(snapshot.kb_id)
                    raise Conflict(
                        f"active version {expected_active}",
                        f"active version {current.active_version_id}",
                    )
                await self._sources.capture_version_baselines(snapshot.kb_id, version_id)
                published = snapshot.model_copy(update={"state": SnapshotState.PUBLISHED})
                await self._snapshots.save(published)
            return published
        swapped = await self._snapshots.compare_and_swap_active(
            snapshot.kb_id, expected_active, version_id
        )
        if not swapped:
            current = await self._knowledge.get(snapshot.kb_id)
            raise Conflict(
                f"active version {expected_active}",
                f"active version {current.active_version_id}",
            )
        published = snapshot.model_copy(update={"state": SnapshotState.PUBLISHED})
        await self._snapshots.save(published)
        return published

    async def rollback(
        self, kb_id: str, target: str, expected_active: str | None
    ) -> Snapshot:
        snapshot = await self._snapshots.get(target)
        if snapshot.kb_id != kb_id:
            raise Conflict(f"version of {kb_id}", f"version of {snapshot.kb_id}")
        if snapshot.state not in {SnapshotState.READY, SnapshotState.PUBLISHED}:
            raise Conflict("ready version", f"state {snapshot.state.value}")
        if not await self._files.verify(snapshot.kb_id, snapshot.version_id):
            raise Conflict("verified snapshot files", "incomplete or corrupt snapshot")
        if self._sources is not None and self._store is not None:
            async with self._store.transaction():
                swapped = await self._snapshots.compare_and_swap_active(
                    kb_id, expected_active, target
                )
                if not swapped:
                    current = await self._knowledge.get(kb_id)
                    raise Conflict(
                        f"active version {expected_active}",
                        f"active version {current.active_version_id}",
                    )
                await self._sources.restore_baselines(kb_id, target)
                if snapshot.state != SnapshotState.PUBLISHED:
                    snapshot = snapshot.model_copy(update={"state": SnapshotState.PUBLISHED})
                    await self._snapshots.save(snapshot)
            return snapshot
        swapped = await self._snapshots.compare_and_swap_active(
            kb_id, expected_active, target
        )
        if not swapped:
            current = await self._knowledge.get(kb_id)
            raise Conflict(
                f"active version {expected_active}",
                f"active version {current.active_version_id}",
            )
        if snapshot.state == SnapshotState.PUBLISHED:
            return snapshot
        published = snapshot.model_copy(update={"state": SnapshotState.PUBLISHED})
        await self._snapshots.save(published)
        return published


def _record_reading(
    entries: dict[str, dict[str, object]],
    revision: Revision,
    parsed: ParsedDocument,
    chunks: list[Chunk],
) -> None:
    """Record the parser's preserved reading text and exact chunk identities.

    The entry is additive and optional: old snapshots have no ``reading.json``
    and still render from the revision's normalized text. It never changes
    ``Revision.digest()`` or chunk identity.
    """
    if not parsed.reading_text.strip():
        return
    entries[revision.revision_id] = {
        "revision_id": revision.revision_id,
        "revision_digest": revision.digest(),
        "reading_format": parsed.reading_format or "text",
        "text": parsed.reading_text.replace("\r\n", "\n").replace("\r", "\n"),
        **({"metadata": parsed.metadata} if parsed.metadata else {}),
        "chunks": [
            {
                "chunk_id": chunk.chunk_id,
                "content_hash": chunk.content_hash,
            }
            for chunk in chunks
            if chunk.revision_id == revision.revision_id
        ],
    }


def _stored_document(revision: Revision) -> ParsedDocument:
    """Chunk stored content when the source bytes are unavailable."""
    if revision.document_id.startswith("web_"):
        from .personal_formats import markdown_document

        return markdown_document(revision.normalized_text)
    text = revision.normalized_text
    end_line = max(1, len(text.splitlines()))
    return ParsedDocument(
        blocks=[
            ParsedBlock(
                text=text,
                locator=Locator(kind="text_lines", start_line=1, end_line=end_line),
                heading=revision.relative_path or revision.document_id,
            )
        ]
        if text.strip()
        else [],
        diagnostics=list(revision.diagnostics),
    )


def _qa_document(pair: QAPair) -> ParsedDocument:
    """A QA pair is chunked as one record with a field-level locator."""
    text = "\n".join(["Question: " + pair.question, "Answer: " + pair.answer])
    return ParsedDocument(
        blocks=[
            ParsedBlock(
                text=text,
                locator=Locator(kind="qa_fields"),
                heading=pair.question[:200],
            )
        ]
    )


def _rebased_chunks(chunks: list[Chunk] | None, version_id: str) -> list[Chunk] | None:
    """Reuse unchanged text and locators under the new snapshot identity."""
    if not chunks:
        return None
    return [chunk.model_copy(update={"version_id": version_id}) for chunk in chunks]


def _baseline_for(
    manifest: SourceManifest,
    indexed_files: list[str],
    previous: SourceManifest | None = None,
    mode: str = "merge",
    acknowledged_paths: set[str] | None = None,
) -> SourceManifest:
    """Preserve unscanned files and merge-mode omissions in the source baseline.

    Mirror may remove absent paths only after an unrestricted successful full
    scan. Merge leaves absent paths intact even when the scan was complete.

    ``acknowledged_paths`` are ``keep_manual`` decisions: the operator saw the
    new source bytes and chose the manual copy. The baseline records those bytes
    so the *same* source state no longer conflicts, while the document keeps the
    manual revision and the divergence record supplies the provenance.
    """
    acknowledged_paths = acknowledged_paths or set()
    indexed = set(indexed_files) | acknowledged_paths
    merged = (
        {entry.relative_path: entry for entry in previous.files}
        if previous is not None
        else {}
    )
    if mode == "mirror" and manifest.complete:
        merged = {}
    for path in manifest.selection.removed_revisions:
        merged.pop(path, None)
    for entry in manifest.files:
        if entry.relative_path in indexed:
            merged[entry.relative_path] = entry
    return manifest.model_copy(
        update={
            "files": list(merged.values()),
            "selection": Selection(),
            "scan_scope": manifest.scan_scope,
            "complete": manifest.complete,
        }
    )


__all__ = [
    "BuildOutcome",
    "BuildRequest",
    "ChangePlanner",
    "IndexBuilder",
    "ReusePlan",
    "SnapshotPublisher",
    "ValidationReport",
]
