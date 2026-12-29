"""Import preview and apply (A1 owner).

Preview is read-only: it computes the same change set a later apply would use
and persists the exact source manifest plus a deterministic hash. Apply requires
that hash and re-verifies the manifest, the file set and the file bytes, so a
file changed after the preview produces a 409 instead of a silent overwrite.

Deletion is only inferred from a complete, successful scan of the same source
scope; a partial manifest never deletes anything.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import TypeAdapter

from qa_contracts.base import utc_now
from qa_contracts.errors import (
    Conflict,
    ErrorDetail,
    NotFound,
    PermissionDenied,
    ProviderUnavailable,
    ValidationFailed,
)
from qa_contracts.knowledge import (
    ConflictDecision,
    ImportConflict,
    ImportPreview,
    ImportPreviewRequest,
    ImportRequest,
    ImportResolution,
    ResolveImportConflicts,
    Selection,
    SourceManifest,
)
from qa_contracts.models import AccessScope
from qa_contracts.operations import Job, JobCommand, JobKind

from .indexing import (
    ABSENT_SOURCE_BASELINE_DIGEST,
    BuildRequest,
    ChangePlanner,
    IndexBuilder,
    require_explicit_removals,
)
from .sources import _has_link_or_junction_component, _is_link_or_junction

#: Validates one persisted decision (tagged union by ``strategy``).
_DECISION = TypeAdapter(ConflictDecision)


@dataclass(slots=True)
class ConflictFacts:
    """Server-observed conflicts and the subset fully described for decisions."""

    paths: list[str] = field(default_factory=list)
    details: list[ImportConflict] = field(default_factory=list)


async def observe_conflicts(
    content: object,
    sources: object,
    source_id: str,
    paths: set[str],
    incoming: Mapping[str, str | None],
    divergences: Mapping[str, Mapping[str, object]] | None = None,
) -> ConflictFacts:
    """Compare live revisions with the last successful source import.

    Every field of an :class:`ImportConflict` comes from server rows, never from
    the request: the caller's decisions are later compared against this snapshot.
    A recorded ``keep_manual`` divergence suppresses the conflict only while the
    source bytes still equal the ones the operator explicitly chose to keep.
    """
    if not paths:
        return ConflictFacts()
    baseline = await sources.get_active_manifest(source_id)
    divergences = divergences or {}
    imported = (
        {entry.relative_path: entry.digest for entry in baseline.files}
        if baseline is not None
        else {}
    )
    revisions = await sources.get_baseline_revisions(source_id)
    active_version = await sources.active_baseline_version(source_id)
    active_revisions = (
        await sources.get_baseline_revisions(source_id, active_version)
        if active_version is not None
        else {}
    )
    facts = ConflictFacts()
    for path in sorted(paths):
        in_baseline = path in imported
        document = await content.find_by_path(source_id, path)
        if not in_baseline and (document is None or document.deleted):
            continue
        latest_id: str | None = None
        if document is not None:
            try:
                latest_id = (await content.latest_revision(document.document_id)).revision_id
            except NotFound:
                latest_id = None
        # Source imports made after a rollback may be newer than the selected
        # active version. They are not manual edits; only a revision not recorded
        # as a source import is a real conflict.
        is_manual_revision = (
            latest_id is not None
            and revisions.get(path) != latest_id
            and active_revisions.get(path) != latest_id
            and not await sources.is_import_revision(source_id, path, latest_id)
        )
        conflict = (
            (document is None or document.deleted or is_manual_revision)
            if in_baseline
            else is_manual_revision
        )
        if not conflict:
            continue
        divergence = divergences.get(path)
        if (
            document is not None
            and not document.deleted
            and divergence is not None
            and divergence.get("source_digest") == incoming.get(path)
            and divergence.get("manual_revision_id") == latest_id
        ):
            # The operator already chose this manual revision for exactly these
            # source bytes. A repeat preview of the same state is not a new
            # decision; a changed manual revision or new source bytes is.
            continue
        facts.paths.append(path)
        baseline_revision = revisions.get(path) or active_revisions.get(path)
        baseline_digest = imported.get(path, ABSENT_SOURCE_BASELINE_DIGEST)
        if (
            document is not None
            and not document.deleted
            and latest_id is not None
            and baseline_revision is not None
        ):
            facts.details.append(
                ImportConflict(
                    source_id=source_id,
                    relative_path=path,
                    document_id=document.document_id,
                    source_baseline_digest=baseline_digest,
                    incoming_source_digest=incoming.get(path),
                    source_baseline_revision_id=baseline_revision,
                    manual_revision_id=latest_id,
                )
            )
    return facts


@dataclass(slots=True)
class SyncResult:
    changes: object
    job: Job | None = None
    diagnostics: list[str] = field(default_factory=list)


def baseline_hash(manifest: SourceManifest | None) -> str:
    """Identity of the baseline a preview was computed against."""
    if manifest is None:
        return ""
    payload = json.dumps(
        [[entry.relative_path, entry.digest, entry.size] for entry in sorted(
            manifest.files, key=lambda item: item.relative_path
        )],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def preview_hash(kb_id: str, manifest: SourceManifest, mode: str) -> str:
    payload = json.dumps(
        {
            "kb_id": kb_id,
            "source_id": manifest.source_id,
            "mode": mode,
            "selection": manifest.selection.model_dump(mode="json"),
            "files": [
                [entry.relative_path, entry.digest, entry.size]
                for entry in sorted(manifest.files, key=lambda item: item.relative_path)
            ],
            "complete": manifest.complete,
            "scan": [manifest.scan_scope, manifest.scan_status],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def canonical_request_hash(req: ResolveImportConflicts) -> str:
    """Stable identity of a resolve request, independent of key/field order.

    Decisions are sorted by their natural key so an equivalent body hashes the
    same; the server compares this against the stored record, not raw JSON text.
    """
    decisions = sorted(
        (item.model_dump(mode="json") for item in req.decisions),
        key=lambda item: (str(item["source_id"]), str(item["relative_path"])),
    )
    payload = {
        "kb_id": req.kb_id,
        "source_id": req.source_id,
        "preview_id": req.preview_id,
        "expected_preview_hash": req.expected_preview_hash,
        "expected_active_version_id": req.expected_active_version_id,
        "decisions": decisions,
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ImportService:
    def __init__(
        self,
        *,
        knowledge: object,
        sources: object,
        previews: object,
        jobs: object,
        builder: IndexBuilder | None = None,
        content: object | None = None,
        files: FileResolver | None = None,
        local_roots: Mapping[str, Path] | None = None,
        upload_root: Path | None = None,
        resolutions: object | None = None,
    ) -> None:
        self._knowledge = knowledge
        self._sources = sources
        self._previews = previews
        self._jobs = jobs
        self._builder = builder
        self._content = content or (builder._content if builder is not None else None)
        self._resolver = files or FileResolver({})
        self._local_roots = {key: Path(value) for key, value in (local_roots or {}).items()}
        self._upload_root = Path(upload_root) if upload_root is not None else None
        self._resolutions = resolutions

    async def preview(
        self, req: ImportPreviewRequest, manifest: SourceManifest
    ) -> ImportPreview:
        await self._knowledge.get(req.kb_id)
        source = await self._sources.get(req.source_id)
        if source.kb_id != req.kb_id:
            raise ValidationFailed(
                [_detail("source_id", "does not belong to the requested knowledge base")]
            )
        if manifest.source_id != req.source_id:
            raise ValidationFailed([_detail("source_id", "does not match the source")])
        if manifest.selection != req.selection:
            raise ValidationFailed([_detail("selection", "does not match the source manifest")])
        previous = await self._sources.get_active_manifest(req.source_id)
        if manifest.selection.removed_revisions and source.kind != "upload":
            raise ValidationFailed([_detail("selection", "explicit deletions require an upload")])
        await require_explicit_removals(self._content, req.source_id, previous, manifest)
        change = ChangePlanner.diff(previous, manifest, req.mode)
        facts = await self._conflict_facts(
            req.source_id,
            set(change.added + change.modified + change.removed + change.unchanged),
            manifest,
        )
        preview = ImportPreview(
            preview_id=f"prev_{uuid.uuid4().hex}",
            kb_id=req.kb_id,
            preview_hash=preview_hash(req.kb_id, manifest, req.mode),
            added=change.added,
            modified=change.modified,
            removed=change.removed,
            conflicts=facts.paths,
            conflict_details=facts.details,
        )
        await self._previews.save(
            preview, manifest, mode=req.mode, baseline_hash=baseline_hash(previous)
        )
        return preview

    async def resolve(
        self,
        req: ResolveImportConflicts,
        access: AccessScope,
        idempotency_key: str,
    ) -> ImportResolution:
        """Freeze an explicit decision set for one preview; write nothing else.

        Every bound fact (preview hash, active version, source baseline revision
        and digest, current manual revision) is re-read from server rows, so a
        client cannot make a concurrent edit look resolved. Resolving does not
        touch documents: only a later, separately validated apply writes.
        """
        if not access.can_manage_kb or req.kb_id not in access.kb_ids:
            raise PermissionDenied("resolve import conflicts")
        if self._resolutions is None:
            raise ProviderUnavailable("conflict resolution storage is not configured")
        if not idempotency_key.strip():
            raise ValidationFailed(
                [_detail("Idempotency-Key", "must not be empty")]
            )
        source = await self._sources.get(req.source_id)
        if source.kb_id != req.kb_id:
            raise ValidationFailed(
                [_detail("source_id", "does not belong to the requested knowledge base")]
            )

        # Idempotency binds the principal, the key and the normalized request.
        # A replay returns the first record even if live state moved on.
        existing = await self._resolutions.find_by_key(
            access.principal_id, idempotency_key
        )
        if existing is not None:
            if existing.request_hash != canonical_request_hash(req):
                raise Conflict(
                    f"idempotency key {idempotency_key} for a different request",
                    f"original request {existing.request_hash}",
                )
            return existing

        recorded = await self._previews.get(req.preview_id)
        preview, recorded_manifest, mode, recorded_baseline = recorded
        if preview.kb_id != req.kb_id:
            raise ValidationFailed([_detail("preview_id", "belongs to another base")])
        if preview.preview_hash != req.expected_preview_hash:
            raise Conflict(
                f"preview hash {req.expected_preview_hash}", f"preview {preview.preview_hash}"
            )
        if baseline_hash(await self._sources.get_active_manifest(req.source_id)) != (
            recorded_baseline
        ):
            raise Conflict("the previewed source baseline", "another import changed the baseline")
        if await self._active_version(req.kb_id) != req.expected_active_version_id:
            raise Conflict(
                f"active version {req.expected_active_version_id}",
                f"active version {await self._active_version(req.kb_id)}",
            )
        observed = await self._current_conflict_details(req.source_id, recorded_manifest)
        _require_complete_decisions(req.decisions, observed)
        record = await self._resolutions.resolve_authorized(req, access, idempotency_key)
        del mode
        return record

    async def apply(
        self,
        req: ImportRequest,
        manifest: SourceManifest,
        access: AccessScope | None = None,
    ) -> Job:
        """Confirm a preview. A resolution is usable only with server access.

        ``access`` is required for ``resolution_id``; a caller that cannot supply
        a server-derived subject cannot use a stored decision, so the legacy
        no-resolution path stays exactly as before (and still fails closed).
        """
        if req.resolution_id is not None and access is None:
            raise PermissionDenied("use import resolution")
        if access is not None and isinstance(access, AccessScope) and (
            req.kb_id not in access.kb_ids
        ):
            # The URL KB was already authorized by the route; this guards the
            # service port too, so a direct caller cannot bypass it.
            raise PermissionDenied("import into knowledge base")
        if self._builder is None:
            raise ProviderUnavailable(
                "chunking is not configured; set explicit QA_CHUNK_TARGET_TOKENS"
                " and QA_CHUNK_OVERLAP_TOKENS before importing"
            )
        recorded = await self._previews.find(
            req.kb_id, req.source_id, req.expected_preview_hash
        )
        if recorded is None:
            raise NotFound("import preview")
        preview_record, recorded_manifest, mode, recorded_baseline = recorded
        source = await self._sources.get(req.source_id)
        if source.kb_id != req.kb_id:
            raise ValidationFailed(
                [_detail("source_id", "does not belong to the requested knowledge base")]
            )
        if manifest.source_id != req.source_id:
            raise ValidationFailed([_detail("source_id", "does not match the source")])
        if manifest.selection != recorded_manifest.selection or manifest.selection != req.selection:
            raise Conflict("the previewed selection", "a different source selection was submitted")
        if mode != req.mode:
            raise Conflict(f"preview mode {mode}", f"request mode {req.mode}")
        if not _same_files(recorded_manifest, manifest):
            raise Conflict(
                "the previewed file set", "a different file set was submitted"
            )
        if manifest.scan_status != "succeeded":
            raise ValidationFailed([_detail("manifest", "source scan did not succeed")])
        current_baseline = await self._sources.get_active_manifest(req.source_id)
        if baseline_hash(current_baseline) != recorded_baseline:
            raise Conflict(
                "the previewed source baseline", "another import changed the baseline"
            )
        resolutions: list[ConflictDecision] = []
        resolution_expected_active: str | None = None
        if req.resolution_id is not None:
            assert access is not None
            resolutions, resolution_expected_active = await self._validated_resolution(
                req, manifest, preview_record, recorded_manifest, access
            )
        if req.resolution_id is None and (
            preview_record.conflicts
            or await self._conflict_paths(
                req.source_id,
                set(
                    preview_record.added
                    + preview_record.modified
                    + preview_record.removed
                )
                | {entry.relative_path for entry in manifest.files},
                manifest,
            )
        ):
            raise Conflict(
                "unchanged source document revisions",
                "manual edits conflict with this import; resolve before applying",
            )
        await require_explicit_removals(self._content, req.source_id, current_baseline, manifest)
        await self._verify(source, manifest)
        # The job key covers the preview *and* the baseline it was computed
        # against, so a re-confirmation after a real change creates a new job
        # while an exact replay still returns the original one. A resolution
        # gets its own key: the same preview may be confirmed again with a
        # different decision set.
        command = JobCommand(
            kind=JobKind.IMPORT,
            payload={
                "kind": "import",
                "kb_id": req.kb_id,
                "source_id": req.source_id,
                "mode": req.mode,
                "preview_id": preview_record.preview_id,
                "preview_hash": preview_record.preview_hash,
                "baseline_hash": recorded_baseline,
                "manifest": manifest.model_dump(mode="json"),
                # §3.2.1: an ordinary import activates the built snapshot;
                # ``stage=true`` is the explicit opt-out that leaves it READY.
                "stage": req.stage,
                **(
                    {
                        "resolution_id": req.resolution_id,
                        "principal_id": access.principal_id if access else None,
                        "expected_active_version_id": (
                            resolution_expected_active
                        ),
                        "decisions": [
                            item.model_dump(mode="json") for item in resolutions
                        ],
                    }
                    if req.resolution_id is not None
                    else {}
                ),
            },
            idempotency_key=(
                preview_record.preview_id + ":" + recorded_baseline
                + (f":{req.resolution_id}" if req.resolution_id is not None else "")
                # Staging changes the outcome (publish vs. leave READY), so an
                # exact replay in the other mode must be a different job.
                + (":stage" if req.stage else "")
            ),
        )
        return await self._jobs.enqueue(command, f"job_{uuid.uuid4().hex}")

    async def _validated_resolution(
        self,
        req: ImportRequest,
        manifest: SourceManifest,
        preview_record: ImportPreview,
        recorded_manifest: SourceManifest,
        access: AccessScope,
    ) -> tuple[list[ConflictDecision], str | None]:
        """Re-validate a stored resolution against the live rows it names.

        A resolution is evidence, never authority: expiration, subject, preview
        identity, active version and every decision's revision/digest are
        re-checked here, then again inside the worker transaction.
        """
        if self._resolutions is None:
            raise ProviderUnavailable("conflict resolution storage is not configured")
        assert req.resolution_id is not None
        resolution = await self._resolutions.get_authorized(
            req.resolution_id, access.principal_id, req.kb_id, req.source_id
        )
        if utc_now() >= resolution.expires_at:
            raise Conflict("an unexpired import resolution", "the resolution expired")
        if preview_record.preview_id != resolution.preview_id or (
            preview_record.preview_hash != resolution.preview_hash
        ):
            raise Conflict("the resolved preview", "the preview changed")
        if resolution.expected_active_version_id != await self._active_version(req.kb_id):
            raise Conflict(
                f"active version {resolution.expected_active_version_id}",
                f"active version {await self._active_version(req.kb_id)}",
            )
        if not _same_files(recorded_manifest, manifest):
            raise Conflict("the resolved file set", "a different file set was submitted")
        observed = await self._current_conflict_details(req.source_id, manifest)
        _require_complete_decisions(list(resolution.decisions), observed)
        return list(resolution.decisions), resolution.expected_active_version_id

    async def _conflict_paths(
        self, source_id: str, paths: set[str], manifest: SourceManifest
    ) -> list[str]:
        facts = await self._conflict_facts(source_id, paths, manifest)
        return facts.paths

    async def _conflict_facts(
        self, source_id: str, paths: set[str], manifest: SourceManifest
    ) -> ConflictFacts:
        if self._content is None:
            return ConflictFacts()
        incoming = {entry.relative_path: entry.digest for entry in manifest.files}
        divergences = (
            await self._resolutions.divergences(source_id)
            if self._resolutions is not None
            else {}
        )
        return await observe_conflicts(
            self._content, self._sources, source_id, paths, incoming, divergences
        )

    async def _current_conflict_details(
        self, source_id: str, manifest: SourceManifest
    ) -> list[ImportConflict]:
        """Server-side re-observation used by resolve and by apply."""
        paths = {entry.relative_path for entry in manifest.files}
        baseline = await self._sources.get_active_manifest(source_id)
        if baseline is not None:
            paths |= {entry.relative_path for entry in baseline.files}
        facts = await self._conflict_facts(source_id, paths, manifest)
        return facts.details

    async def _active_version(self, kb_id: str) -> str | None:
        knowledge = await self._knowledge.get(kb_id)
        return knowledge.active_version_id

    async def _verify(self, source: object, manifest: SourceManifest) -> None:
        paths = self.file_paths(source, manifest)
        for entry in manifest.files:
            path = paths[entry.relative_path]
            if path.stat().st_size != entry.size:
                raise Conflict(
                    f"{entry.relative_path} size {entry.size}",
                    f"actual size {path.stat().st_size}",
                )
            if await _sha256(path) != entry.digest:
                raise Conflict(
                    f"{entry.relative_path} digest {entry.digest}", "actual digest differs"
                )

    async def scan(self, source: object, selection: Selection) -> SourceManifest:
        """Server-side scan of an authorized source; the client never sends a path."""
        kind = getattr(source, "kind", "")
        source_id = str(getattr(source, "source_id", ""))
        if kind == "local_root":
            if selection.removed_revisions:
                raise ValidationFailed([
                    _detail("selection", "explicit deletions require an upload")
                ])
            root_id = getattr(source, "root_id", None)
            if not root_id or self._local_roots is None or root_id not in self._local_roots:
                raise ValidationFailed(
                    [_detail("root_id", "source root is not configured on this server")]
                )
            from .sources import LocalSource, SourceRoot

            local = LocalSource(SourceRoot(root_id=root_id, path=self._local_roots[root_id]))
            manifest = await local.scan(selection)
            return manifest.model_copy(update={"source_id": source_id})
        if kind == "upload":
            recorded = await self._sources.get_upload_manifest(source_id)
            if recorded is None:
                raise Conflict("a completed upload batch", "no upload has been completed")
            return recorded
        raise ValidationFailed([_detail("source_id", "has an unsupported source kind")])

    def file_paths(
        self, source: object, manifest: SourceManifest
    ) -> dict[str, Path]:
        """Authorized bytes for a verified manifest (local root or upload store)."""
        source_id = str(getattr(source, "source_id", ""))
        if getattr(source, "kind", "") == "upload":
            if self._upload_root is None:
                raise ValidationFailed([_detail("uploads", "upload storage is not configured")])
            root = self._upload_root / _source_key(source_id)
            return self._resolve_under(root, manifest)
        root_id = getattr(source, "root_id", None)
        if root_id is not None and str(root_id) in self._local_roots:
            root = self._local_roots[str(root_id)]
            return FileResolver({source_id: root}).resolve(source_id, manifest)
        # A resolver injected with an authorized path for this source id is an
        # equally explicit authorization; it never accepts a client path.
        return self._resolver.resolve(source_id, manifest)

    @staticmethod
    def _resolve_under(root: Path, manifest: SourceManifest) -> dict[str, Path]:
        if _is_link_or_junction(root):
            raise ValidationFailed(
                [_detail("relative_path", "escapes the authorized source root")]
            )
        authorized = root.resolve()
        resolved: dict[str, Path] = {}
        for entry in manifest.files:
            raw = root / _upload_digest_key(entry.digest) / entry.relative_path
            if _has_link_or_junction_component(root, raw):
                raise ValidationFailed(
                    [_detail("relative_path", "escapes the authorized source root")]
                )
            try:
                candidate = raw.resolve(strict=True)
            except OSError as exc:
                raise Conflict(
                    f"uploaded bytes for {entry.relative_path}",
                    "the verified upload file is missing",
                ) from exc
            if not candidate.is_relative_to(authorized) or _is_link_or_junction(candidate):
                raise ValidationFailed(
                    [_detail("relative_path", "escapes the authorized source root")]
                )
            resolved[entry.relative_path] = candidate
        return resolved

    async def sync(
        self,
        source: object,
        selection: Selection,
        access: AccessScope,
        mode: str = "merge",
        stage: bool = False,
    ) -> Job:
        """Poll-style sync: scan, preview and enqueue in one server-side action."""
        if mode not in {"merge", "mirror"}:
            raise ValidationFailed([_detail("mode", "must be 'merge' or 'mirror'")])
        source_id = str(getattr(source, "source_id", ""))
        kb_id = str(getattr(source, "kb_id", ""))
        manifest = await self.scan(source, selection)
        if manifest.scan_status != "succeeded":
            raise Conflict("a successful scan", "the source scan failed")
        preview = await self.preview(
            ImportPreviewRequest(
                kb_id=kb_id, source_id=source_id, mode=mode, selection=selection
            ),
            manifest,
        )
        return await self.apply(
            ImportRequest(
                kb_id=kb_id,
                source_id=source_id,
                mode=mode,
                selection=selection,
                expected_preview_hash=preview.preview_hash,
                stage=stage,
            ),
            manifest,
            access,
        )

    async def execute(
        self,
        job: Job,
        *,
        files: Mapping[str, Path],
        should_cancel: Callable[[], Awaitable[bool]] | None = None,
    ) -> object:
        payload = await self._jobs.payload(job.job_id)
        if payload.get("kind") != "import":
            raise ValidationFailed([_detail("job", "is not an import job")])
        if self._builder is None:
            raise ProviderUnavailable("chunking is not configured for import execution")
        manifest = SourceManifest.model_validate(payload["manifest"])
        decisions = [
            _DECISION.validate_python(item) for item in payload.get("decisions", [])
        ]
        return await self._builder.build(
            BuildRequest(
                kb_id=str(payload["kb_id"]),
                source_id=str(payload["source_id"]),
                manifest=manifest,
                files=files,
                mode=str(payload["mode"]),
                expected_baseline_hash=str(payload["baseline_hash"])
                if "baseline_hash" in payload else None,
                resolution_id=str(payload["resolution_id"])
                if payload.get("resolution_id") is not None else None,
                decisions=decisions,
                principal_id=str(payload["principal_id"])
                if payload.get("principal_id") is not None else None,
                expected_active_version_id=(
                    str(payload["expected_active_version_id"])
                    if payload.get("expected_active_version_id") is not None else None
                ),
                should_cancel=should_cancel,
            )
        )


class FileResolver:
    """Authorized file locations for a verified source manifest."""

    def __init__(self, roots: Mapping[str, Path]) -> None:
        self._roots = {key: Path(value) for key, value in roots.items()}

    @staticmethod
    def default_roots(roots: Mapping[str, Path]) -> dict[str, Path]:
        """Source IDs may differ from their root IDs; the composition root adds both."""
        return {key: Path(value) for key, value in roots.items()}

    def with_source(self, source_id: str, root: Path) -> FileResolver:
        merged = dict(self._roots)
        merged[source_id] = Path(root)
        return FileResolver(merged)

    def resolve(self, source_id: str, manifest: SourceManifest) -> dict[str, Path]:
        root = self._roots.get(source_id)
        if root is None:
            raise ValidationFailed([_detail("source_id", "has no authorized local root")])
        if _is_link_or_junction(root):
            raise ValidationFailed(
                [_detail("relative_path", "escapes the authorized source root")]
            )
        authorized = root.resolve()
        resolved: dict[str, Path] = {}
        for entry in manifest.files:
            raw = root / entry.relative_path
            if _has_link_or_junction_component(root, raw):
                raise ValidationFailed(
                    [_detail("relative_path", "escapes the authorized source root")]
                )
            try:
                candidate = raw.resolve(strict=True)
            except OSError as exc:
                raise Conflict(
                    f"file {entry.relative_path}", "file disappeared after the scan"
                ) from exc
            if not candidate.is_relative_to(authorized) or _is_link_or_junction(candidate):
                raise ValidationFailed(
                    [_detail("relative_path", "escapes the authorized source root")]
                )
            resolved[entry.relative_path] = candidate
        return resolved

    async def verify_manifest(self, manifest: SourceManifest) -> None:
        resolved = self.resolve(manifest.source_id, manifest)
        for entry in manifest.files:
            path = resolved[entry.relative_path]
            if path.stat().st_size != entry.size:
                raise Conflict(
                    f"{entry.relative_path} size {entry.size}",
                    f"actual size {path.stat().st_size}",
                )
            digest = await _sha256(path)
            if digest != entry.digest:
                raise Conflict(
                    f"{entry.relative_path} digest {entry.digest}", f"actual {digest}"
                )


def _source_key(source_id: str) -> str:
    return hashlib.sha256(source_id.encode("utf-8")).hexdigest()


def _upload_digest_key(digest: str) -> str:
    return hashlib.sha256(digest.encode("utf-8")).hexdigest()


async def _sha256(path: Path) -> str:
    import asyncio

    def compute() -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()

    return await asyncio.to_thread(compute)


def _same_files(recorded: SourceManifest, submitted: SourceManifest) -> bool:
    recorded_files = {
        entry.relative_path: (entry.digest, entry.size) for entry in recorded.files
    }
    submitted_files = {
        entry.relative_path: (entry.digest, entry.size) for entry in submitted.files
    }
    return recorded_files == submitted_files


def _detail(field: str, reason: str) -> ErrorDetail:
    return ErrorDetail(field=field, reason=reason)


def _require_complete_decisions(
    decisions: list[ConflictDecision], observed: list[ImportConflict]
) -> None:
    """Every live conflict needs exactly one decision bound to server facts.

    Comparing against freshly observed rows (rather than trusting the decision
    payload) is what turns a concurrent manual edit or source change into a 409
    instead of a decision that silently applies to the wrong revision.
    """
    if len(decisions) != len(observed):
        raise Conflict(
            f"{len(observed)} conflict decisions",
            f"{len(decisions)} decisions; every conflicted path needs one",
        )
    by_path = {item.relative_path: item for item in observed}
    if len(by_path) != len(observed):
        raise Conflict("one observed conflict per path", "duplicate observed paths")
    seen: set[str] = set()
    for decision in decisions:
        fact = by_path.get(decision.relative_path)
        if fact is None:
            raise Conflict(
                f"a conflict on {decision.relative_path}",
                "the path is no longer conflicted or was not previewed",
            )
        if decision.relative_path in seen:
            raise Conflict("one decision per path", f"duplicate {decision.relative_path}")
        seen.add(decision.relative_path)
        bound = (
            (decision.source_id, decision.document_id)
            == (fact.source_id, fact.document_id)
            and decision.source_baseline_revision_id == fact.source_baseline_revision_id
            and decision.manual_revision_id == fact.manual_revision_id
            and decision.source_baseline_digest == fact.source_baseline_digest
            and decision.incoming_source_digest == fact.incoming_source_digest
        )
        if not bound:
            raise Conflict(
                f"the previewed conflict on {decision.relative_path}",
                "source or manual state changed since the preview",
            )


def decision_for(
    decisions: list[ConflictDecision], relative_path: str
) -> ConflictDecision | None:
    for decision in decisions:
        if decision.relative_path == relative_path:
            return decision
    return None


__all__ = [
    "ConflictFacts",
    "FileResolver",
    "ImportService",
    "SyncResult",
    "decision_for",
    "observe_conflicts",
    "preview_hash",
]
