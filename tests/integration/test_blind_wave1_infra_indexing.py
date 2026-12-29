"""Wave 1 Worker B 1-to-1 regression tests for KBManagement/indexing and Infrastructure.

Covers all 15 assigned defects:
- B-P0-01: FileSnapshotStore path traversal, drive-relative colon, control chars
- B-P1-25: FileSnapshotStore symlink & Windows NTFS junction rejection
- B-P2-23: Unwired PublishedSnapshotReader.load_revision -> FeatureNotImplemented
- B-P0-07: Conflict resolution across removed & unchanged buckets (all 4 modes)
- B-P0-08: Subsequent unrelated import preserves prior keep_manual baseline revisions
- B-P1-31: IndexBuilder._commit enforces expected_revisions against concurrent writes
- B-P2-17: Source import preserves reading.json for web/non-source documents
- B-P2-24: IndexBuilder._reparse bounds file reads before buffering in memory
- B-P1-27: SQLiteStore per-instance tx ContextVar, connection lock, savepoint cleanup
- B-P1-28: DenseIndex thread-safe cache/matrix access bounded by _MAX_CACHED
- B-P1-29: SQLiteModelRepository.disable_profile CAS & put_profile duplicate revision
- B-P1-30: SQLiteModelRepository.save_model preserves remote verified & locally adapted roles
- B-P1-32: SQLiteJobRepository UTC microsecond normalization in _iso & lease comparisons
- B-P2-18: SQLiteConversationRepository.find_idempotent session_id & operation scoping
- B-P2-19: SQLiteQARepository.list & SQLiteFeedbackRepository.list_issues limit >= 1
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from kb_management.chunking import Chunker
from kb_management.indexing import READING_FILE, BuildRequest, IndexBuilder
from kb_management.parsers import ParseOptions, ParserRegistry
from qa_contracts.answers import EffectiveInference, Session, SubmitAnswer
from qa_contracts.base import utc_now
from qa_contracts.errors import Conflict, FeatureNotImplemented, NotFound, ResourceGone
from qa_contracts.knowledge import (
    Chunk,
    ChunkProfile,
    ContentKind,
    KnowledgeBase,
    Locator,
    ManifestFile,
    Revision,
    Source,
    SourceManifest,
)
from qa_contracts.models import (
    EXTERNAL_RUNTIME_ID,
    EmbeddingProfile,
    InferencePolicy,
    InferenceProfile,
    InferenceSelection,
    ModelIdentity,
    ModelRef,
    ModelRole,
    ModelVerification,
    Presence,
    RuntimeKind,
    RuntimeStatus,
)
from qa_contracts.operations import AccessScope, JobCommand, JobEvent, JobKind, JobState
from qa_contracts.ports import VectorIndexBatch, VectorIndexRow
from qa_contracts.selection import AutoSelection, HistoryPolicy, PinnedKBTarget, ResolvedScope
from qa_infrastructure.indexes import BM25Index, DenseIndex
from qa_infrastructure.repositories import (
    SQLiteContentRepository,
    SQLiteConversationRepository,
    SQLiteFeedbackRepository,
    SQLiteImportResolutionRepository,
    SQLiteJobRepository,
    SQLiteKnowledgeRepository,
    SQLiteModelRepository,
    SQLiteQARepository,
    SQLiteSnapshotRepository,
    SQLiteSourceRepository,
    _iso,
)
from qa_infrastructure.snapshots import (
    MANIFEST_FILE,
    FileSnapshotStore,
    PublishedRevisionEvidenceReader,
    PublishedSnapshotReader,
    SnapshotCitationMetadataWriter,
)
from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import ChunkingSettings, Settings
from qa_service.worker import run_once

_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64


async def _open_store(path: Path) -> SQLiteStore:
    await SQLiteStore(path).migrate("head")
    store = SQLiteStore(path)
    await store.open()
    return store


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_bytes(root: Path, rel: str, text: str) -> bytes:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = text.encode("utf-8")
    path.write_bytes(raw)
    return raw


class _ConflictAppEnv:
    def __init__(self, client: TestClient, root: Path) -> None:
        self.client = client
        self.root = root

    def create_kb(self, name: str = "kb") -> str:
        resp = self.client.post("/v1/kbs", json={"name": name, "description": ""})
        assert resp.status_code == 201, resp.text
        return resp.json()["kb_id"]

    def create_source(self, kb_id: str, source_id: str = "src1", root_id: str = "root1") -> dict:
        resp = self.client.post(
            f"/v1/kbs/{kb_id}/sources",
            json={
                "source_id": source_id,
                "kb_id": kb_id,
                "kind": "local_root",
                "root_id": root_id,
                "display_name": "corpus",
                "revision": "r1",
            },
        )
        assert resp.status_code == 201, resp.text
        return resp.json()

    def preview(self, kb_id: str, mode: str = "merge", source_id: str = "src1") -> dict:
        resp = self.client.post(
            f"/v1/kbs/{kb_id}/imports/preview",
            json={"kb_id": kb_id, "source_id": source_id, "mode": mode},
        )
        assert resp.status_code == 202, resp.text
        return resp.json()

    def apply(
        self, kb_id: str, preview_hash: str, *, mode: str = "merge", source_id: str = "src1", **kw
    ) -> dict:
        resp = self.client.post(
            f"/v1/kbs/{kb_id}/imports",
            json={
                "kb_id": kb_id,
                "source_id": source_id,
                "mode": mode,
                "expected_preview_hash": preview_hash,
                **kw,
            },
        )
        assert resp.status_code == 202, resp.text
        return resp.json()

    def run_worker(self) -> None:
        container = self.client.app.state.container

        async def _drain() -> None:
            for _ in range(10):
                if await run_once(container) is None:
                    return

        asyncio.run(_drain())

    def import_and_publish(self, kb_id: str, mode: str = "merge") -> dict:
        prev = self.preview(kb_id, mode=mode)
        receipt = self.apply(kb_id, prev["preview_hash"], mode=mode)
        self.run_worker()
        job = self.client.get(f"/v1/jobs/{receipt['job_id']}").json()
        assert job["state"] == "succeeded", job
        return job

    def active_version(self, kb_id: str) -> str | None:
        return self.client.get(f"/v1/kbs/{kb_id}").json()["active_version_id"]

    def document(self, document_id: str) -> dict:
        resp = self.client.get(f"/v1/documents/{document_id}")
        assert resp.status_code == 200, resp.text
        return resp.json()

    def documents(self, kb_id: str) -> list[dict]:
        resp = self.client.get(f"/v1/kbs/{kb_id}/documents")
        assert resp.status_code == 200, resp.text
        return resp.json()["items"]

    def chunks(self, kb_id: str, version_id: str) -> list[Chunk]:
        store = FileSnapshotStore(self.client.app.state.container.settings.data_dir / "snapshots")
        return asyncio.run(store.load_all_chunks(kb_id, version_id))


@pytest.fixture()
def conflict_env(tmp_path: Path):
    db = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(db).migrate("head"))
    root = tmp_path / "corpus"
    root.mkdir()
    settings = Settings(
        mode="operational",
        data_dir=tmp_path / "var",
        source_roots={"root1": root},
        chunking=ChunkingSettings(target_tokens=120, overlap_tokens=20),
    )
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        yield _ConflictAppEnv(client, root)


# ---------------------------------------------------------------------------
# 1. B-P0-01: FileSnapshotStore path traversal, drive-relative colon, control chars
# ---------------------------------------------------------------------------


async def test_b_p0_01_snapshot_store_blocks_traversal_colons_and_control_chars(
    tmp_path: Path,
) -> None:
    root = tmp_path / "snapshots"
    victim = root / "victim_dir"
    victim.mkdir(parents=True)
    marker = victim / "keep.txt"
    marker.write_text("precious", encoding="utf-8")

    store = FileSnapshotStore(root)

    # discard("../victim_dir") must refuse and never delete victim_dir.
    with pytest.raises(ValueError):
        await store.discard("../victim_dir")
    assert victim.is_dir()
    assert marker.read_text(encoding="utf-8") == "precious"

    # write_revision with traversal / drive-relative / control characters must fail.
    handle = await store.stage([], kb_id="kb1", version_id="v1")
    for bad_rev in ("../../escaped_rev", "C:escape", "rev\x00null", "rev\nline", "..", "."):
        with pytest.raises(ValueError):
            await store.write_revision(
                handle,
                Revision(revision_id=bad_rev, document_id="doc1", normalized_text="x"),
            )
    assert not (root / "escaped_rev.json").exists()
    assert not (tmp_path / "escaped_rev.json").exists()

    # _safe rejects colons, control chars, and trailing dots/spaces (Windows NTFS aliasing).
    for bad_id in (
        "C:escape",
        "kb:stream",
        "kb\x01id",
        "kb\rid",
        "",
        ".",
        "..",
        "a/b",
        "a\\b",
        "kb1.",
        "kb1 ",
        "kb1--v3.",
        "v3 ",
    ):
        with pytest.raises(ValueError):
            store.version_dir(bad_id, "v1")
        with pytest.raises(ValueError):
            await store.stage([], kb_id=bad_id, version_id="v1")
        with pytest.raises(ValueError):
            await store.verify(bad_id, "v1")
    with pytest.raises(ValueError):
        await store.stage([], kb_id="kb1", version_id="v3.")
    with pytest.raises(ValueError):
        await store.discard("kb1--v3.")
    with pytest.raises(ValueError):
        await store.write_sealed_file(handle, "sub/file\x00.json", b"{}")


# ---------------------------------------------------------------------------
# 2. B-P1-25: FileSnapshotStore rejects symlinks and Windows NTFS junctions
# ---------------------------------------------------------------------------


async def test_b_p1_25_snapshot_seal_and_verify_reject_junctions_and_symlinks(
    tmp_path: Path, monkeypatch
) -> None:
    store = FileSnapshotStore(tmp_path / "snapshots")
    outside = tmp_path / "outside_secret"
    outside.mkdir()
    (outside / "secret.txt").write_text("do not leak", encoding="utf-8")

    # (a) Seal rejects Windows NTFS junction inside staging directory.
    handle = await store.stage(["a.md"], kb_id="kb1", version_id="v1")
    staging_dir = store.root / "staging" / handle

    if sys.platform == "win32":
        junction = staging_dir / "linked_ext"
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        assert junction.is_junction()

        with pytest.raises(ValueError, match="symlink or junction"):
            await store.seal(handle, kb_id="kb1", version_id="v1")
        assert not store.version_dir("kb1", "v1").exists()

        # Remove junction and seal cleanly, then inject junction into sealed dir.
        junction.rmdir()
        await store.seal(handle, kb_id="kb1", version_id="v1")
        assert await store.verify("kb1", "v1") is True

        version_dir = store.version_dir("kb1", "v1")
        sealed_junction = version_dir / "ext_junc"
        proc2 = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(sealed_junction), str(outside)],
            capture_output=True,
            text=True,
        )
        assert proc2.returncode == 0, proc2.stderr
        # Even if an attacker forged the manifest digest for the junctioned file,
        # verify() must refuse the junction without following it.
        manifest_path = version_dir / MANIFEST_FILE
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["digests"]["ext_junc/secret.txt"] = _sha(b"do not leak")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        assert await store.verify("kb1", "v1") is False

        # Clean up junction so pytest tmp_path teardown is clean.
        sealed_junction.rmdir()

        # A version directory that is itself a junction must also be rejected.
        junc_ver = store.root / "versions" / "kb1" / "v_junc"
        proc3 = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junc_ver), str(version_dir)],
            capture_output=True,
            text=True,
        )
        assert proc3.returncode == 0, proc3.stderr
        assert await store.verify("kb1", "v_junc") is False
        junc_ver.rmdir()
    else:
        sym = staging_dir / "linked_ext"
        sym.symlink_to(outside, target_is_directory=True)
        with pytest.raises(ValueError, match="symlink or junction"):
            await store.seal(handle, kb_id="kb1", version_id="v1")
        sym.unlink()
        await store.seal(handle, kb_id="kb1", version_id="v1")
        assert await store.verify("kb1", "v1") is True

    # Also verify symlink check works even when filesystem symlinks are mocked.
    handle2 = await store.stage([], kb_id="kb1", version_id="v2")
    extra = store.root / "staging" / handle2 / "fake_link.txt"
    extra.write_text("hi", encoding="utf-8")
    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: True if self.name == "fake_link.txt" else orig_is_symlink(self),
    )
    with pytest.raises(ValueError, match="symlink or junction"):
        await store.seal(handle2, kb_id="kb1", version_id="v2")


async def test_b_p1_25_intermediate_and_intra_versions_links_rejected_cleanly(
    tmp_path: Path, monkeypatch
) -> None:
    store = FileSnapshotStore(tmp_path / "snapshots")
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "keep.txt"
    marker.write_text("safe", encoding="utf-8")

    # Seal a real snapshot kb1/v1.
    handle = await store.stage(["a.md"], kb_id="kb1", version_id="v1")
    await store.write_revision(
        handle, Revision(revision_id="rev1", document_id="doc1", normalized_text="ok")
    )
    await store.seal(handle, kb_id="kb1", version_id="v1")
    assert await store.verify("kb1", "v1") is True

    def _link_dir(link: Path, target: Path) -> None:
        if sys.platform == "win32":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 0, proc.stderr
        else:
            link.symlink_to(target, target_is_directory=True)

    # 1. Intra-versions intermediate kb directory junction: versions/kb_alias -> versions/kb1.
    kb_alias = store.root / "versions" / "kb_alias"
    _link_dir(kb_alias, store.root / "versions" / "kb1")
    try:
        with pytest.raises(ValueError, match="symlink or junction"):
            store.version_dir("kb_alias", "v1")
        with pytest.raises(ValueError, match="symlink or junction"):
            await store.open("kb_alias", "v1")
        # verify() returns False cleanly instead of raising 500 ValueError.
        assert await store.verify("kb_alias", "v1") is False
        # Readers raise ResourceGone cleanly on tampered version path.
        with pytest.raises(ResourceGone):
            await store.load_all_chunks("kb_alias", "v1")
        with pytest.raises(ResourceGone):
            await store.load_chunks("kb_alias", "v1", ["c1"])
        with pytest.raises(ResourceGone):
            await store.load_revision("kb_alias", "v1", "rev1")
    finally:
        kb_alias.rmdir() if sys.platform == "win32" else kb_alias.unlink()

    # 2. External leaf junction: versions/kb1/v_ext -> outside.
    v_ext = store.root / "versions" / "kb1" / "v_ext"
    _link_dir(v_ext, outside)
    try:
        assert await store.verify("kb1", "v_ext") is False
        with pytest.raises(ValueError, match="symlink or junction"):
            await store.open("kb1", "v_ext")
        # Invalid IDs STILL raise ValueError in verify().
        with pytest.raises(ValueError):
            await store.verify("../bad", "v1")
        with pytest.raises(ValueError):
            await store.verify("kb1", "v1.")
    finally:
        v_ext.rmdir() if sys.platform == "win32" else v_ext.unlink()

    # 3. Intermediate staging root link: staging -> outside must block stage/discard/_staging.
    staging_store = FileSnapshotStore(tmp_path / "linked_staging_store")
    staging_store.root.mkdir(parents=True)
    linked_staging = staging_store.root / "staging"
    _link_dir(linked_staging, outside)
    try:
        with pytest.raises(ValueError, match="symlink or junction"):
            await staging_store.stage([], kb_id="kb1", version_id="v1")
        with pytest.raises(ValueError, match="symlink or junction"):
            await staging_store.discard("kb1--v1")
        with pytest.raises(ValueError, match="symlink or junction"):
            staging_store._staging("kb1--v1")
        assert marker.read_text(encoding="utf-8") == "safe"
    finally:
        linked_staging.rmdir() if sys.platform == "win32" else linked_staging.unlink()

    # 4. Cross-platform monkeypatch check for intermediate link detection in _verify_dir.
    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: True if self.name == "revisions" else orig_is_symlink(self),
    )
    assert await store.verify("kb1", "v1") is False


# ---------------------------------------------------------------------------
# 3. B-P2-23: Unwired PublishedSnapshotReader & PublishedRevisionEvidenceReader
# ---------------------------------------------------------------------------


async def test_b_p2_23_unwired_snapshot_reader_load_revision_raises_feature_not_implemented(
) -> None:
    reader = PublishedSnapshotReader()
    access = AccessScope(principal_id="p1", kb_ids=["kb1"])
    with pytest.raises(FeatureNotImplemented):
        await reader.load_revision("rev1", access)

    evidence = PublishedRevisionEvidenceReader(reader)
    rev = Revision(revision_id="rev1", document_id="doc1", normalized_text="body")
    with pytest.raises(FeatureNotImplemented):
        await evidence.load_document_chunks(rev, "kb1", access)


# ---------------------------------------------------------------------------
# 4. B-P0-07: Conflict resolution across removed & unchanged buckets
# ---------------------------------------------------------------------------


def _stage_manual_edit(
    env: _ConflictAppEnv, kb_id: str, doc_id: str, text: str
) -> dict:
    detail = env.document(doc_id)
    resp = env.client.patch(
        f"/v1/documents/{doc_id}",
        json={
            "kb_id": kb_id,
            "title": "manual",
            "text": text,
            "stage": True,
            "expected_revision_id": detail["document"]["latest_revision_id"],
        },
    )
    assert resp.status_code == 200, resp.text
    return env.document(doc_id)


def _resolve(
    env: _ConflictAppEnv,
    kb_id: str,
    preview: dict,
    strategy: str,
    key: str,
    path: str = "a.md",
) -> dict:
    conflict = next(item for item in preview["conflict_details"] if item["relative_path"] == path)
    resp = env.client.post(
        f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
        json={
            "kb_id": kb_id,
            "source_id": "src1",
            "preview_id": preview["preview_id"],
            "expected_preview_hash": preview["preview_hash"],
            "expected_active_version_id": env.active_version(kb_id),
            "decisions": [{"strategy": strategy, **conflict}],
        },
        headers={"Idempotency-Key": key},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_b_p0_07_removed_keep_manual_preserves_doc_and_records_null_divergence(
    conflict_env: _ConflictAppEnv,
) -> None:
    kb_id = conflict_env.create_kb()
    conflict_env.create_source(kb_id)
    _write_bytes(conflict_env.root, "a.md", "source a v1\n")
    _write_bytes(conflict_env.root, "b.md", "source b v1\n")
    conflict_env.import_and_publish(kb_id, mode="mirror")

    docs = {d["title"]: d["document_id"] for d in conflict_env.documents(kb_id)}
    doc_a = docs["a.md"]
    manual_a = _stage_manual_edit(conflict_env, kb_id, doc_a, "manual kept after delete\n")

    (conflict_env.root / "a.md").unlink()
    preview = conflict_env.preview(kb_id, mode="mirror")
    assert preview["removed"] == ["a.md"]
    assert preview["conflicts"] == ["a.md"]
    assert preview["conflict_details"][0]["incoming_source_digest"] is None

    resolution = _resolve(conflict_env, kb_id, preview, "keep_manual", "rem-keep-1")
    receipt = conflict_env.apply(
        kb_id,
        preview["preview_hash"],
        mode="mirror",
        resolution_id=resolution["resolution_id"],
    )
    conflict_env.run_worker()
    job = conflict_env.client.get(f"/v1/jobs/{receipt['job_id']}").json()
    assert job["state"] == "succeeded", job
    ver = job["result_version_id"]

    # Document a.md is still active with its manual text and present in the snapshot.
    after_a = conflict_env.document(doc_a)
    assert after_a["document"]["deleted"] is False
    assert after_a["revision"]["normalized_text"] == "manual kept after delete\n"
    snapshot = conflict_env.client.get(f"/v1/versions/{ver}").json()
    assert doc_a in snapshot["document_revisions"]
    chunk_texts = [c.text for c in conflict_env.chunks(kb_id, ver)]
    assert any("manual kept after delete" in t for t in chunk_texts)

    # Divergence recorded with source_digest=None.
    store = SQLiteStore(conflict_env.client.app.state.container.settings.data_dir / "qa.sqlite3")

    async def _get_div():
        await store.open()
        try:
            return await SQLiteImportResolutionRepository(store).divergences("src1")
        finally:
            await store.close()

    divergences = asyncio.run(_get_div())
    assert divergences["a.md"]["source_digest"] is None
    assert divergences["a.md"]["manual_revision_id"] == manual_a["document"]["latest_revision_id"]


def test_b_p0_07_removed_fork_document_creates_standalone_copy_before_deleting_source(
    conflict_env: _ConflictAppEnv,
) -> None:
    kb_id = conflict_env.create_kb()
    conflict_env.create_source(kb_id)
    _write_bytes(conflict_env.root, "a.md", "source a v1\n")
    conflict_env.import_and_publish(kb_id, mode="mirror")

    doc_a = conflict_env.documents(kb_id)[0]["document_id"]
    _stage_manual_edit(conflict_env, kb_id, doc_a, "manual copy saved from removal\n")

    (conflict_env.root / "a.md").unlink()
    preview = conflict_env.preview(kb_id, mode="mirror")
    assert preview["removed"] == ["a.md"]
    assert preview["conflicts"] == ["a.md"]

    resolution = _resolve(conflict_env, kb_id, preview, "fork_document", "rem-fork-1")
    receipt = conflict_env.apply(
        kb_id,
        preview["preview_hash"],
        mode="mirror",
        resolution_id=resolution["resolution_id"],
    )
    conflict_env.run_worker()
    job = conflict_env.client.get(f"/v1/jobs/{receipt['job_id']}").json()
    assert job["state"] == "succeeded", job
    ver = job["result_version_id"]

    # Source-tracked document is deleted; standalone fork exists and is indexed.
    assert conflict_env.document(doc_a)["document"]["deleted"] is True
    active_docs = conflict_env.documents(kb_id)
    assert len(active_docs) == 1
    fork_id = active_docs[0]["document_id"]
    assert fork_id != doc_a
    fork_detail = conflict_env.document(fork_id)
    assert fork_detail["revision"]["source_id"] is None
    assert fork_detail["revision"]["relative_path"] is None
    assert fork_detail["revision"]["normalized_text"] == "manual copy saved from removal\n"

    snapshot = conflict_env.client.get(f"/v1/versions/{ver}").json()
    assert set(snapshot["document_revisions"]) == {fork_id}
    chunk_texts = [c.text for c in conflict_env.chunks(kb_id, ver)]
    assert any("manual copy saved from removal" in t for t in chunk_texts)


def test_b_p0_07_unchanged_keep_manual_does_not_duplicate_chunks(
    conflict_env: _ConflictAppEnv,
) -> None:
    kb_id = conflict_env.create_kb()
    conflict_env.create_source(kb_id)
    _write_bytes(conflict_env.root, "a.md", "source unchanged v1\n")
    conflict_env.import_and_publish(kb_id)

    doc_a = conflict_env.documents(kb_id)[0]["document_id"]
    manual_a = _stage_manual_edit(conflict_env, kb_id, doc_a, "manual edit on unchanged\n")

    # Disk file did NOT change: conflict is in the unchanged bucket.
    preview = conflict_env.preview(kb_id)
    assert preview["added"] == []
    assert preview["modified"] == []
    assert preview["removed"] == []
    assert preview["conflicts"] == ["a.md"]

    resolution = _resolve(conflict_env, kb_id, preview, "keep_manual", "unch-keep-1")
    receipt = conflict_env.apply(
        kb_id, preview["preview_hash"], resolution_id=resolution["resolution_id"]
    )
    conflict_env.run_worker()
    job = conflict_env.client.get(f"/v1/jobs/{receipt['job_id']}").json()
    assert job["state"] == "succeeded", job
    ver = job["result_version_id"]

    chunks = conflict_env.chunks(kb_id, ver)
    assert len({c.chunk_id for c in chunks}) == len(chunks)
    assert any("manual edit on unchanged" in c.text for c in chunks)
    assert not any("source unchanged v1" in c.text for c in chunks)
    assert conflict_env.document(doc_a)["revision"]["revision_id"] == (
        manual_a["document"]["latest_revision_id"]
    )
    # Subsequent preview with identical disk file now reports 0 conflicts.
    assert conflict_env.preview(kb_id)["conflicts"] == []


@pytest.mark.parametrize("strategy", ["use_source", "fork_document"])
def test_b_p0_07_unchanged_use_source_and_fork_document_reparse_source(
    conflict_env: _ConflictAppEnv, strategy: str
) -> None:
    kb_id = conflict_env.create_kb()
    conflict_env.create_source(kb_id)
    _write_bytes(conflict_env.root, "a.md", "original source body\n")
    conflict_env.import_and_publish(kb_id)

    doc_a = conflict_env.documents(kb_id)[0]["document_id"]
    manual_a = _stage_manual_edit(conflict_env, kb_id, doc_a, "manual override body\n")

    preview = conflict_env.preview(kb_id)
    assert preview["modified"] == []
    assert preview["conflicts"] == ["a.md"]

    resolution = _resolve(conflict_env, kb_id, preview, strategy, f"unch-{strategy}")
    receipt = conflict_env.apply(
        kb_id, preview["preview_hash"], resolution_id=resolution["resolution_id"]
    )
    conflict_env.run_worker()
    job = conflict_env.client.get(f"/v1/jobs/{receipt['job_id']}").json()
    assert job["state"] == "succeeded", job
    ver = job["result_version_id"]

    after_a = conflict_env.document(doc_a)
    assert after_a["revision"]["normalized_text"].strip() == "original source body"
    assert after_a["revision"]["parent_revision_id"] == manual_a["document"]["latest_revision_id"]

    chunk_texts = [c.text for c in conflict_env.chunks(kb_id, ver)]
    assert any("original source body" in t for t in chunk_texts)

    active_docs = conflict_env.documents(kb_id)
    if strategy == "fork_document":
        forks = [d for d in active_docs if d["document_id"] != doc_a]
        assert len(forks) == 1
        fork_detail = conflict_env.document(forks[0]["document_id"])
        assert fork_detail["revision"]["source_id"] is None
        assert fork_detail["revision"]["normalized_text"] == "manual override body\n"
        assert any("manual override body" in t for t in chunk_texts)
    else:
        assert len(active_docs) == 1
        assert not any("manual override body" in t for t in chunk_texts)

    # Follow-up preview is conflict-free because source ownership was restored.
    assert conflict_env.preview(kb_id)["conflicts"] == []


@pytest.mark.parametrize("strategy", ["use_source", "keep_manual", "fork_document"])
def test_b_p0_07_removed_keep_manual_then_readded_conflicts_and_resolves(
    conflict_env: _ConflictAppEnv, strategy: str
) -> None:
    kb_id = conflict_env.create_kb()
    conflict_env.create_source(kb_id)
    _write_bytes(conflict_env.root, "a.md", "source a v1\n")
    _write_bytes(conflict_env.root, "b.md", "source b v1\n")
    conflict_env.import_and_publish(kb_id, mode="mirror")

    docs = {d["title"]: d["document_id"] for d in conflict_env.documents(kb_id)}
    doc_a = docs["a.md"]
    orig_rev_a = conflict_env.document(doc_a)["document"]["latest_revision_id"]
    manual_a = _stage_manual_edit(conflict_env, kb_id, doc_a, "manual kept after delete\n")
    manual_rev_a = manual_a["document"]["latest_revision_id"]

    # Step 1: Delete a.md on disk and resolve with keep_manual.
    (conflict_env.root / "a.md").unlink()
    prev_del = conflict_env.preview(kb_id, mode="mirror")
    assert prev_del["removed"] == ["a.md"]
    assert prev_del["conflicts"] == ["a.md"]
    res_keep = _resolve(conflict_env, kb_id, prev_del, "keep_manual", f"del-keep-{strategy}")
    rec_keep = conflict_env.apply(
        kb_id,
        prev_del["preview_hash"],
        mode="mirror",
        resolution_id=res_keep["resolution_id"],
    )
    conflict_env.run_worker()
    job_keep = conflict_env.client.get(f"/v1/jobs/{rec_keep['job_id']}").json()
    assert job_keep["state"] == "succeeded", job_keep

    # Step 2: Recreate a.md on disk with new content.
    new_bytes = _write_bytes(conflict_env.root, "a.md", "recreated source a v2\n")
    prev_readd = conflict_env.preview(kb_id, mode="mirror")
    assert prev_readd["added"] == ["a.md"]
    assert prev_readd["conflicts"] == ["a.md"]
    assert len(prev_readd["conflict_details"]) == 1
    detail = prev_readd["conflict_details"][0]
    assert detail["relative_path"] == "a.md"
    assert detail["document_id"] == doc_a
    assert detail["source_baseline_revision_id"] == orig_rev_a
    assert detail["manual_revision_id"] == manual_rev_a
    assert detail["source_baseline_digest"] == "absent"
    assert detail["incoming_source_digest"] == _sha(new_bytes)

    # Step 3: Applying without a resolution MUST fail closed with 409 Conflict.
    refused = conflict_env.client.post(
        f"/v1/kbs/{kb_id}/imports",
        json={
            "kb_id": kb_id,
            "source_id": "src1",
            "mode": "mirror",
            "expected_preview_hash": prev_readd["preview_hash"],
        },
    )
    assert refused.status_code == 409, refused.text
    assert conflict_env.document(doc_a)["revision"]["normalized_text"] == (
        "manual kept after delete\n"
    )

    # Step 4: Resolve explicitly and verify durable outcome + divergence state.
    res_readd = _resolve(conflict_env, kb_id, prev_readd, strategy, f"readd-{strategy}")
    rec_readd = conflict_env.apply(
        kb_id,
        prev_readd["preview_hash"],
        mode="mirror",
        resolution_id=res_readd["resolution_id"],
    )
    conflict_env.run_worker()
    job_readd = conflict_env.client.get(f"/v1/jobs/{rec_readd['job_id']}").json()
    assert job_readd["state"] == "succeeded", job_readd
    ver = job_readd["result_version_id"]

    store = SQLiteStore(conflict_env.client.app.state.container.settings.data_dir / "qa.sqlite3")

    async def _get_div():
        await store.open()
        try:
            return await SQLiteImportResolutionRepository(store).divergences("src1")
        finally:
            await store.close()

    divergences = asyncio.run(_get_div())
    chunk_texts = [c.text for c in conflict_env.chunks(kb_id, ver)]

    if strategy == "use_source":
        assert conflict_env.document(doc_a)["revision"]["normalized_text"].strip() == (
            "recreated source a v2"
        )
        assert "a.md" not in divergences
        assert any("recreated source a v2" in t for t in chunk_texts)
        assert not any("manual kept after delete" in t for t in chunk_texts)
        assert conflict_env.preview(kb_id, mode="mirror")["conflicts"] == []
    elif strategy == "fork_document":
        assert conflict_env.document(doc_a)["revision"]["normalized_text"].strip() == (
            "recreated source a v2"
        )
        assert "a.md" not in divergences
        forks = [
            d
            for d in conflict_env.documents(kb_id)
            if d["document_id"] not in {doc_a, docs["b.md"]}
        ]
        assert len(forks) == 1
        assert conflict_env.document(forks[0]["document_id"])["revision"]["normalized_text"] == (
            "manual kept after delete\n"
        )
        assert any("recreated source a v2" in t for t in chunk_texts)
        assert any("manual kept after delete" in t for t in chunk_texts)
        assert conflict_env.preview(kb_id, mode="mirror")["conflicts"] == []
    else:
        assert conflict_env.document(doc_a)["revision"]["normalized_text"] == (
            "manual kept after delete\n"
        )
        assert divergences["a.md"]["source_digest"] == _sha(new_bytes)
        assert any("manual kept after delete" in t for t in chunk_texts)
        assert not any("recreated source a v2" in t for t in chunk_texts)
        assert conflict_env.preview(kb_id, mode="mirror")["conflicts"] == []
        _write_bytes(conflict_env.root, "a.md", "recreated source a v3\n")
        assert conflict_env.preview(kb_id, mode="mirror")["conflicts"] == ["a.md"]


# ---------------------------------------------------------------------------
# 5. B-P0-08: Unrelated import must not clobber prior keep_manual baseline
# ---------------------------------------------------------------------------


def test_b_p0_08_unrelated_import_preserves_prior_keep_manual_baseline_revisions(
    conflict_env: _ConflictAppEnv,
) -> None:
    kb_id = conflict_env.create_kb()
    conflict_env.create_source(kb_id)
    _write_bytes(conflict_env.root, "a.md", "a source v1\n")
    _write_bytes(conflict_env.root, "b.md", "b source v1\n")
    conflict_env.import_and_publish(kb_id)

    docs = {d["title"]: d["document_id"] for d in conflict_env.documents(kb_id)}
    doc_a = docs["a.md"]
    orig_rev_a = conflict_env.document(doc_a)["document"]["latest_revision_id"]
    manual_a = _stage_manual_edit(conflict_env, kb_id, doc_a, "manual a forever\n")
    manual_rev_a = manual_a["document"]["latest_revision_id"]

    # Import 2: a.md changes on disk -> operator chooses keep_manual.
    _write_bytes(conflict_env.root, "a.md", "a source v2\n")
    prev2 = conflict_env.preview(kb_id)
    res2 = _resolve(conflict_env, kb_id, prev2, "keep_manual", "p0-08-keep")
    rec2 = conflict_env.apply(kb_id, prev2["preview_hash"], resolution_id=res2["resolution_id"])
    conflict_env.run_worker()
    job2 = conflict_env.client.get(f"/v1/jobs/{rec2['job_id']}").json()
    assert job2["state"] == "succeeded", job2

    # Import 3: ONLY b.md changes on disk (unrelated import, no decisions).
    _write_bytes(conflict_env.root, "b.md", "b source v2\n")
    prev3 = conflict_env.preview(kb_id)
    assert prev3["conflicts"] == []
    assert prev3["modified"] == ["b.md"]
    rec3 = conflict_env.apply(kb_id, prev3["preview_hash"])
    conflict_env.run_worker()
    job3 = conflict_env.client.get(f"/v1/jobs/{rec3['job_id']}").json()
    assert job3["state"] == "succeeded", job3

    # Verify baseline revision_ids for a.md was NOT overwritten with manual_rev_a.
    store = SQLiteStore(conflict_env.client.app.state.container.settings.data_dir / "qa.sqlite3")

    async def _check_baseline():
        await store.open()
        try:
            sources = SQLiteSourceRepository(store)
            revs = await sources.get_baseline_revisions("src1")
            is_imp = await sources.is_import_revision("src1", "a.md", manual_rev_a)
            return revs, is_imp
        finally:
            await store.close()

    baseline_revs, is_imp = asyncio.run(_check_baseline())
    assert baseline_revs["a.md"] == orig_rev_a
    assert is_imp is False

    # Import 4: a.md changes on disk again -> MUST report conflict and refuse silent overwrite.
    _write_bytes(conflict_env.root, "a.md", "a source v3\n")
    prev4 = conflict_env.preview(kb_id)
    assert prev4["conflicts"] == ["a.md"]
    refused = conflict_env.client.post(
        f"/v1/kbs/{kb_id}/imports",
        json={"kb_id": kb_id, "source_id": "src1", "expected_preview_hash": prev4["preview_hash"]},
    )
    assert refused.status_code == 409
    assert conflict_env.document(doc_a)["revision"]["normalized_text"] == "manual a forever\n"


# ---------------------------------------------------------------------------
# 6. B-P1-31: IndexBuilder._commit honors expected_revisions
# ---------------------------------------------------------------------------


async def test_b_p1_31_commit_enforces_expected_revisions_against_concurrent_writes(
    tmp_path: Path,
) -> None:
    store = await _open_store(tmp_path / "qa.sqlite3")
    try:
        knowledge = SQLiteKnowledgeRepository(store)
        sources = SQLiteSourceRepository(store)
        content = SQLiteContentRepository(store)
        snapshots = SQLiteSnapshotRepository(store)
        files = FileSnapshotStore(tmp_path / "snapshots")
        bm25 = BM25Index(tmp_path / "indexes")
        await knowledge.create(
            KnowledgeBase(kb_id="kb1", name="kb1", etag="e1", updated_at=utc_now())
        )
        await sources.put(
            Source(
                source_id="src1",
                kb_id="kb1",
                kind="local_root",
                root_id="r1",
                display_name="s",
                revision="r1",
            ),
            None,
        )

        # Case A: Concurrent creation of a brand-new source path before _commit runs.
        src_dir = tmp_path / "src"
        new_bytes = _write_bytes(src_dir, "new.md", "# New\n\nInitial text.\n")
        manifest_a = SourceManifest(
            source_id="src1",
            scan_scope="full",
            scan_status="succeeded",
            complete=True,
            files=[
                ManifestFile(
                    relative_path="new.md", digest=_sha(new_bytes), size=len(new_bytes)
                )
            ],
        )

        class _RacingKeywordWriter:
            def __init__(self, inner: BM25Index, hook) -> None:
                self._inner = inner
                self._hook = hook

            async def build(self, chunks: list[Chunk], profile: str) -> str:
                await self._hook()
                return await self._inner.build(chunks, profile)

            async def build_empty(self, kb_id: str, version_id: str, profile: str) -> str:
                return await self._inner.build_empty(kb_id, version_id, profile)

        async def _inject_concurrent_create() -> None:
            await content.append_revision(
                "doc_raced_new",
                Revision(
                    revision_id="rev_raced_new",
                    document_id="doc_raced_new",
                    parent_revision_id=None,
                    content_kind=ContentKind.DOCUMENT,
                    source_id="src1",
                    relative_path="new.md",
                    normalized_text="raced content",
                ),
                None,
                kb_id="kb1",
                title="new.md",
            )

        builder_a = IndexBuilder(
            knowledge=knowledge,
            sources=sources,
            content=content,
            snapshots=snapshots,
            files=files,
            parser=ParserRegistry(),
            splitter=Chunker(),
            keyword_writer=_RacingKeywordWriter(bm25, _inject_concurrent_create),
            chunk_profile=ChunkProfile(target_tokens=120, overlap_tokens=20),
            store=store,
        )
        with pytest.raises(Conflict):
            await builder_a.build(
                BuildRequest(
                    kb_id="kb1",
                    source_id="src1",
                    manifest=manifest_a,
                    files={"new.md": src_dir / "new.md"},
                )
            )
        # Concurrent creation survived untouched.
        raced_doc = await content.find_by_path("src1", "new.md")
        assert raced_doc is not None
        assert raced_doc.document_id == "doc_raced_new"
        assert raced_doc.latest_revision_id == "rev_raced_new"

        # Case B: Concurrent revision appended to an existing doc before _commit runs.
        mod_bytes = _write_bytes(src_dir, "new.md", "# New\n\nUpdated text.\n")
        manifest_b = SourceManifest(
            source_id="src1",
            scan_scope="full",
            scan_status="succeeded",
            complete=True,
            files=[
                ManifestFile(
                    relative_path="new.md", digest=_sha(mod_bytes), size=len(mod_bytes)
                )
            ],
        )

        async def _inject_concurrent_update() -> None:
            await content.append_revision(
                "doc_raced_new",
                Revision(
                    revision_id="rev_raced_v2",
                    document_id="doc_raced_new",
                    parent_revision_id="rev_raced_new",
                    content_kind=ContentKind.DOCUMENT,
                    source_id="src1",
                    relative_path="new.md",
                    normalized_text="raced v2",
                ),
                "rev_raced_new",
                kb_id="kb1",
                title="new.md",
            )

        builder_b = IndexBuilder(
            knowledge=knowledge,
            sources=sources,
            content=content,
            snapshots=snapshots,
            files=files,
            parser=ParserRegistry(),
            splitter=Chunker(),
            keyword_writer=_RacingKeywordWriter(bm25, _inject_concurrent_update),
            chunk_profile=ChunkProfile(target_tokens=120, overlap_tokens=20),
            store=store,
        )
        with pytest.raises(Conflict):
            await builder_b.build(
                BuildRequest(
                    kb_id="kb1",
                    source_id="src1",
                    manifest=manifest_b,
                    files={"new.md": src_dir / "new.md"},
                )
            )
        after = await content.find_by_path("src1", "new.md")
        assert after is not None
        assert after.latest_revision_id == "rev_raced_v2"
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 7. B-P2-17: Source import retains reading.json for web / non-source documents
# ---------------------------------------------------------------------------


async def test_b_p2_17_source_import_retains_reading_json_for_web_articles(
    tmp_path: Path,
) -> None:
    store = await _open_store(tmp_path / "qa.sqlite3")
    try:
        knowledge = SQLiteKnowledgeRepository(store)
        sources = SQLiteSourceRepository(store)
        content = SQLiteContentRepository(store)
        snapshots = SQLiteSnapshotRepository(store)
        files = FileSnapshotStore(tmp_path / "snapshots")
        bm25 = BM25Index(tmp_path / "indexes")
        await knowledge.create(
            KnowledgeBase(kb_id="kb1", name="kb1", etag="e1", updated_at=utc_now())
        )
        await sources.put(
            Source(
                source_id="src1",
                kb_id="kb1",
                kind="local_root",
                root_id="r1",
                display_name="s",
                revision="r1",
            ),
            None,
        )
        # Seed a web article with YAML frontmatter (not yet in any published snapshot).
        web_text = (
            "---\ntitle: Web Note\nsource_url: https://example.com/note\n---\n\n"
            "# Heading\n\nImportant web paragraph.\n"
        )
        web_rev = Revision(
            revision_id="rev_web_1",
            document_id="web_article_1",
            content_kind=ContentKind.DOCUMENT,
            source_id=None,
            relative_path=None,
            normalized_text=web_text,
        )
        await content.append_revision(
            "web_article_1", web_rev, None, kb_id="kb1", title="Web Note"
        )

        # Now run a source import into the same KB.
        src_dir = tmp_path / "src"
        raw = _write_bytes(src_dir, "local.md", "# Local\n\nLocal file text.\n")
        manifest = SourceManifest(
            source_id="src1",
            scan_scope="full",
            scan_status="succeeded",
            complete=True,
            files=[ManifestFile(relative_path="local.md", digest=_sha(raw), size=len(raw))],
        )
        builder = IndexBuilder(
            knowledge=knowledge,
            sources=sources,
            content=content,
            snapshots=snapshots,
            files=files,
            parser=ParserRegistry(),
            splitter=Chunker(),
            keyword_writer=bm25,
            chunk_profile=ChunkProfile(target_tokens=120, overlap_tokens=20),
            store=store,
            citation_metadata_writer=SnapshotCitationMetadataWriter(knowledge=knowledge),
        )
        outcome = await builder.build(
            BuildRequest(
                kb_id="kb1",
                source_id="src1",
                manifest=manifest,
                files={"local.md": src_dir / "local.md"},
            )
        )
        assert outcome.snapshot is not None
        raw_reading = await files.read_sealed_file("kb1", outcome.snapshot.version_id, READING_FILE)
        reading = json.loads(raw_reading.decode("utf-8"))
        assert "rev_web_1" in reading
        assert reading["rev_web_1"]["reading_format"] == "markdown"
        assert "Important web paragraph." in reading["rev_web_1"]["text"]
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 8. B-P2-24: IndexBuilder._reparse bounds file reads before buffering in RAM
# ---------------------------------------------------------------------------


async def test_b_p2_24_reparse_bounds_file_reads_on_oversized_and_growing_files(
    tmp_path: Path, monkeypatch
) -> None:
    store = await _open_store(tmp_path / "qa.sqlite3")
    try:
        knowledge = SQLiteKnowledgeRepository(store)
        sources = SQLiteSourceRepository(store)
        content = SQLiteContentRepository(store)
        snapshots = SQLiteSnapshotRepository(store)
        files = FileSnapshotStore(tmp_path / "snapshots")
        bm25 = BM25Index(tmp_path / "indexes")
        await knowledge.create(
            KnowledgeBase(kb_id="kb1", name="kb1", etag="e1", updated_at=utc_now())
        )
        await sources.put(
            Source(
                source_id="src1",
                kb_id="kb1",
                kind="local_root",
                root_id="r1",
                display_name="s",
                revision="r1",
            ),
            None,
        )

        # (a) Oversized file rejected via stat().st_size without reading file contents.
        big_file = tmp_path / "big.txt"
        big_bytes = b"A" * 512
        big_file.write_bytes(big_bytes)

        bytes_read = 0
        orig_open = Path.open

        def _counting_open(self: Path, mode: str = "r", *args, **kwargs):
            stream = orig_open(self, mode, *args, **kwargs)
            if self == big_file and "b" in mode:
                orig_read = stream.read

                def _tracked_read(size: int = -1):
                    nonlocal bytes_read
                    chunk = orig_read(size)
                    bytes_read += len(chunk)
                    return chunk

                stream.read = _tracked_read  # type: ignore[method-assign]
            return stream

        monkeypatch.setattr(Path, "open", _counting_open)

        parser = ParserRegistry(default_options=ParseOptions(max_bytes=64))
        builder = IndexBuilder(
            knowledge=knowledge,
            sources=sources,
            content=content,
            snapshots=snapshots,
            files=files,
            parser=parser,
            splitter=Chunker(),
            keyword_writer=bm25,
            chunk_profile=ChunkProfile(target_tokens=120, overlap_tokens=20),
            store=store,
        )
        manifest_big = SourceManifest(
            source_id="src1",
            scan_scope="full",
            scan_status="succeeded",
            complete=True,
            files=[ManifestFile(relative_path="big.txt", digest=_sha(big_bytes), size=512)],
        )
        outcome = await builder.build(
            BuildRequest(
                kb_id="kb1",
                source_id="src1",
                manifest=manifest_big,
                files={"big.txt": big_file},
            )
        )
        assert outcome.failed is True
        assert any("FILE_TOO_LARGE" in d.message for d in outcome.diagnostics)
        assert bytes_read == 0

        # (b) TOCTOU growth after stat(): bounded read stops at limit + 1 bytes.
        orig_stat = Path.stat

        def _fake_small_stat(self: Path, *args, **kwargs):
            st = orig_stat(self, *args, **kwargs)
            if self == big_file:
                return SimpleNamespace(st_size=32, st_mode=st.st_mode)
            return st

        monkeypatch.setattr(Path, "stat", _fake_small_stat)
        manifest_small = SourceManifest(
            source_id="src1",
            scan_scope="full",
            scan_status="succeeded",
            complete=True,
            files=[ManifestFile(relative_path="big.txt", digest=_sha(b"A" * 32), size=32)],
        )
        with pytest.raises(Conflict, match="file changed"):
            await builder.build(
                BuildRequest(
                    kb_id="kb1",
                    source_id="src1",
                    manifest=manifest_small,
                    files={"big.txt": big_file},
                )
            )
        assert 0 < bytes_read <= 33
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 9. B-P1-27: SQLiteStore per-instance tx ContextVar, conn lock, savepoints
# ---------------------------------------------------------------------------


async def test_b_p1_27_sqlite_store_isolation_concurrency_and_savepoint_cleanup(
    tmp_path: Path, monkeypatch
) -> None:
    store_a = await _open_store(tmp_path / "a.sqlite3")
    store_b = await _open_store(tmp_path / "b.sqlite3")
    try:
        # Per-instance ContextVar: tx on store_a does NOT mark store_b as in-tx.
        async with store_a.transaction():
            assert store_a._active_tx_id is not None
            assert store_a._in_tx.get() == store_a._active_tx_id
            assert store_a._is_in_active_tx() is True
            assert store_b._in_tx.get() is None
            assert store_b._is_in_active_tx() is False
            # Concurrent queries inside store_a's transaction must serialize cleanly.
            results = await asyncio.gather(
                *(store_a.fetchone("SELECT ? AS n", (i,)) for i in range(40))
            )
            assert [row["n"] for row in results] == list(range(40))

            # Concurrent work on store_b runs independently with its own lock.
            b_results = await asyncio.gather(
                *(store_b.fetchone("SELECT ? AS n", (i,)) for i in range(20))
            )
            assert [row["n"] for row in b_results] == list(range(20))

            # Nested savepoint failure rolls back and cleans up _savepoints.
            with pytest.raises(RuntimeError, match="boom"):
                async with store_a.transaction():
                    assert len(store_a._savepoints) == 1
                    raise RuntimeError("boom")
            assert store_a._savepoints == []

            # Failed SAVEPOINT statement must never leak onto _savepoints.
            orig_statement = store_a._statement

            async def _fail_savepoint(sql: str) -> None:
                if sql.startswith("SAVEPOINT "):
                    raise RuntimeError("savepoint failed")
                await orig_statement(sql)

            monkeypatch.setattr(store_a, "_statement", _fail_savepoint)
            with pytest.raises(RuntimeError, match="savepoint failed"):
                async with store_a.transaction():
                    pass
            assert store_a._savepoints == []
            monkeypatch.setattr(store_a, "_statement", orig_statement)
    finally:
        await store_a.close()
        await store_b.close()


async def test_b_p1_27_nested_savepoints_serialize_siblings_and_tasks_do_not_leak_tx(
    tmp_path: Path,
) -> None:
    store = await _open_store(tmp_path / "nested.sqlite3")
    try:
        await store.execute("CREATE TABLE sp_items (k TEXT PRIMARY KEY)")

        # 1. Same-task deep nesting: commit inner + rollback inner must not deadlock.
        async with store.transaction():
            await store.execute("INSERT INTO sp_items (k) VALUES (?)", ("outer",))
            async with store.transaction():
                await store.execute("INSERT INTO sp_items (k) VALUES (?)", ("sp1",))
                with pytest.raises(RuntimeError, match="inner-abort"):
                    async with store.transaction():
                        await store.execute("INSERT INTO sp_items (k) VALUES (?)", ("sp2_bad",))
                        raise RuntimeError("inner-abort")
                async with store.transaction():
                    await store.execute("INSERT INTO sp_items (k) VALUES (?)", ("sp2_good",))
        rows = [row["k"] for row in await store.fetchall("SELECT k FROM sp_items ORDER BY k")]
        assert rows == ["outer", "sp1", "sp2_good"]
        assert store._savepoints == []

        # 2. Concurrent sibling nested transactions via asyncio.gather inside outer tx.
        async with store.transaction():
            async def nested_slow() -> str:
                async with store.transaction():
                    await store.execute("INSERT INTO sp_items (k) VALUES (?)", ("sib_slow",))
                    await asyncio.sleep(0.03)
                    return "slow"

            async def nested_fast_fail() -> str:
                async with store.transaction():
                    await store.execute("INSERT INTO sp_items (k) VALUES (?)", ("sib_bad",))
                    await asyncio.sleep(0.005)
                    raise ValueError("sib-rollback")

            async def nested_fast_ok() -> str:
                async with store.transaction():
                    await store.execute("INSERT INTO sp_items (k) VALUES (?)", ("sib_fast",))
                    return "fast"

            outcomes = await asyncio.gather(
                nested_slow(), nested_fast_fail(), nested_fast_ok(), return_exceptions=True
            )
            assert outcomes[0] == "slow"
            assert isinstance(outcomes[1], ValueError)
            assert outcomes[2] == "fast"

            # Nested gather inside a savepoint must also serialize cleanly without deadlock.
            async with store.transaction():
                async def child(label: str, delay: float) -> None:
                    async with store.transaction():
                        await store.execute("INSERT INTO sp_items (k) VALUES (?)", (label,))
                        await asyncio.sleep(delay)

                await asyncio.gather(child("deep_a", 0.02), child("deep_b", 0.005))

        rows = [row["k"] for row in await store.fetchall("SELECT k FROM sp_items ORDER BY k")]
        assert rows == ["deep_a", "deep_b", "outer", "sib_fast", "sib_slow", "sp1", "sp2_good"]
        assert store._savepoints == []

        # 3. Background task spawned via asyncio.create_task inside a tx outliving the tx
        # must NEVER leak _in_tx after the outer tx exits.
        tx_exited = asyncio.Event()
        bg_observed_active: list[bool] = []

        async def outliving_task() -> None:
            await tx_exited.wait()
            bg_observed_active.append(store._is_in_active_tx())
            async with store.transaction():
                await store.execute("INSERT INTO sp_items (k) VALUES (?)", ("from_bg",))

        async with store.transaction():
            bg = asyncio.create_task(outliving_task())
            await store.execute("INSERT INTO sp_items (k) VALUES (?)", ("from_outer",))
        tx_exited.set()
        await bg

        assert bg_observed_active == [False]
        rows = [row["k"] for row in await store.fetchall("SELECT k FROM sp_items ORDER BY k")]
        assert "from_outer" in rows and "from_bg" in rows
        assert store._active_tx_id is None
        assert store._savepoints == []
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 10. B-P1-28: DenseIndex thread-safe cache/matrix access bounded by _MAX_CACHED
# ---------------------------------------------------------------------------


async def test_b_p1_28_dense_index_concurrent_search_thread_safe_and_bounded(
    tmp_path: Path,
) -> None:
    index = DenseIndex(root=tmp_path / "dense", numpy_enabled=True)
    identity = ModelIdentity(
        model_id="local:embed",
        exact_tag="embed:1",
        digest=_DIGEST_A,
        identity_status="resolved",
        runtime_target_id="ollama-local",
    )
    profile = EmbeddingProfile(
        profile_key="emb-v1",
        model_id="local:embed",
        digest=_DIGEST_A,
        dimension=4,
        normalized=True,
        identity=identity,
    )

    chunks_by_key: dict[tuple[str, str, str], Chunk] = {}
    scopes = []
    for i in range(8):
        kb_id = f"kb{i}"
        version_id = f"v{i}"
        text = f"document text {i}"
        content_hash = _sha(text.encode("utf-8"))
        chunk = Chunk(
            chunk_id=f"c{i}",
            kb_id=kb_id,
            version_id=version_id,
            revision_id=f"r{i}",
            content_hash=content_hash,
            text=text,
            locator=Locator(kind="text_lines", start_line=1, end_line=1),
            ordinal=0,
        )
        chunks_by_key[(kb_id, version_id, chunk.chunk_id)] = chunk
        vec = [1.0 if j == (i % 4) else 0.1 for j in range(4)]
        ref = await index.build(
            VectorIndexBatch(
                kb_id=kb_id,
                version_id=version_id,
                profile=profile,
                rows=[
                    VectorIndexRow(
                        kb_id=kb_id,
                        version_id=version_id,
                        vector=vec,
                        chunk_id=chunk.chunk_id,
                        revision_id=chunk.revision_id,
                        content_hash=content_hash,
                    )
                ],
            )
        )
        from qa_contracts.knowledge import SearchScope

        scopes.append(
            (
                SearchScope(
                    kb_id=kb_id,
                    version_id=version_id,
                    keyword_profile="zh-bm25-v1",
                    index_ref="0" * 64,
                    embedding_profile="emb-v1",
                    vector_index_ref=ref,
                    embedding_fingerprint=profile,
                ),
                ResolvedScope(
                    scope_id=f"s{i}",
                    targets=[PinnedKBTarget(kb_id=kb_id, version_id=version_id)],
                ),
                AccessScope(principal_id="u1", kb_ids=[kb_id]),
                vec,
                chunk.chunk_id,
            )
        )

    class _EvidenceReader:
        async def load_chunks(
            self, chunk_ids: list[str], scope: ResolvedScope, access: AccessScope
        ) -> list[Chunk]:
            target = scope.targets[0]
            return [chunks_by_key[(target.kb_id, target.version_id, cid)] for cid in chunk_ids]

    reader = _EvidenceReader()
    tasks = []
    expected_ids = []
    for n in range(80):
        scope, resolved, access, vec, cid = scopes[n % len(scopes)]
        tasks.append(
            index.search_authorized(
                vec, scope, 1, resolved_scope=resolved, access=access, evidence_reader=reader
            )
        )
        expected_ids.append(cid)

    results = await asyncio.gather(*tasks)
    assert [hits[0].chunk_id for hits in results] == expected_ids
    assert len(index._cache) <= index._MAX_CACHED
    assert len(index._matrices) <= index._MAX_CACHED
    assert index.cache_hits + index.cache_misses == 80


# ---------------------------------------------------------------------------
# 11. B-P1-29: SQLiteModelRepository.disable_profile CAS & put_profile reuse
# ---------------------------------------------------------------------------


async def test_b_p1_29_profile_disable_cas_and_duplicate_revision_raise_conflict(
    tmp_path: Path,
) -> None:
    store = await _open_store(tmp_path / "qa.sqlite3")
    try:
        repo = SQLiteModelRepository(store)
        t0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        p1 = InferenceProfile(
            profile_id="prof1",
            revision="rev1",
            roles={},
            policy_default=InferencePolicy.LOCAL_ONLY,
            created_at=t0,
        )
        p2 = InferenceProfile(
            profile_id="prof1",
            revision="rev2",
            roles={},
            policy_default=InferencePolicy.LOCAL_ONLY,
            created_at=t0 + timedelta(seconds=5),
        )
        await repo.put_profile(p1, None)
        await repo.put_profile(p2, "rev1")

        # Stale revision cannot disable the newer revision rev2.
        with pytest.raises(Conflict):
            await repo.disable_profile("prof1", "rev1")
        assert (await repo.get_profile("prof1", None)).revision == "rev2"

        # Reusing historical revision rev1 must raise Conflict (not sqlite3.IntegrityError).
        p_reuse = InferenceProfile(
            profile_id="prof1",
            revision="rev1",
            roles={},
            policy_default=InferencePolicy.LOCAL_ONLY,
            created_at=t0 + timedelta(seconds=10),
        )
        with pytest.raises(Conflict):
            await repo.put_profile(p_reuse, "rev2")

        # Disabling with latest revision succeeds.
        disabled = await repo.disable_profile("prof1", "rev2")
        assert disabled.revision == "rev2"
        with pytest.raises(NotFound):
            await repo.get_profile("prof1", None)

        # Recreating with historical revision rev1 after disable also raises Conflict.
        with pytest.raises(Conflict):
            await repo.put_profile(p_reuse, None)
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 12. B-P1-30: SQLiteModelRepository.save_model preserves remote verified & adapted roles
# ---------------------------------------------------------------------------


async def test_b_p1_30_save_model_preserves_remote_verified_and_locally_adapted_roles(
    tmp_path: Path,
) -> None:
    store = await _open_store(tmp_path / "qa.sqlite3")
    try:
        repo = SQLiteModelRepository(store)
        # 1. Remote model with deployment_revision=None (e.g. openai-compatible generator).
        remote_model = ModelRef(
            model_id=f"{EXTERNAL_RUNTIME_ID}:abc",
            runtime_target_id=EXTERNAL_RUNTIME_ID,
            exact_tag="gpt-4o",
            identity_status="unresolved",
            digest=None,
            deployment_revision=None,
        )
        await repo.replace_model_catalog(EXTERNAL_RUNTIME_ID, [remote_model])
        await repo.save_verification(
            ModelVerification(
                model_id=remote_model.model_id,
                target_id=EXTERNAL_RUNTIME_ID,
                verified_roles=[ModelRole.GENERATOR],
                locally_adapted_roles=[ModelRole.SUPPORT_CHECKER, ModelRole.TOKEN_COUNTER],
            ),
            deployment_revision=None,
            remote=True,
        )
        # Rediscover via replace_model_catalog and direct save_model.
        await repo.replace_model_catalog(EXTERNAL_RUNTIME_ID, [remote_model])
        after_replace = await repo.get_model(remote_model.model_id)
        assert after_replace.verified_roles == [ModelRole.GENERATOR]
        assert set(after_replace.locally_adapted_roles) == {
            ModelRole.SUPPORT_CHECKER,
            ModelRole.TOKEN_COUNTER,
        }
        await repo.save_model(remote_model)
        after_direct = await repo.get_model(remote_model.model_id)
        assert after_direct.verified_roles == [ModelRole.GENERATOR]
        assert set(after_direct.locally_adapted_roles) == {
            ModelRole.SUPPORT_CHECKER,
            ModelRole.TOKEN_COUNTER,
        }

        # 2. Local resolved model: digest change clears verified_roles, keeps locally_adapted_roles.
        await repo.save_discovery(
            __import__("qa_contracts.models", fromlist=["DiscoveryReport"]).DiscoveryReport(
                report_id="d1",
                host_id="h1",
                runtimes=[
                    RuntimeStatus(
                        target_id="ollama-local",
                        kind=RuntimeKind.OLLAMA,
                        installed=Presence.PRESENT,
                        running=Presence.PRESENT,
                    )
                ],
            )
        )
        local_a = ModelRef(
            model_id="ollama-local:qwen",
            runtime_target_id="ollama-local",
            exact_tag="qwen:latest",
            installed=Presence.PRESENT,
            downloaded=Presence.PRESENT,
            identity_status="resolved",
            digest=_DIGEST_A,
        )
        await repo.save_model(local_a)
        await repo.save_verification(
            ModelVerification(
                model_id=local_a.model_id,
                target_id="ollama-local",
                verified_roles=[ModelRole.GENERATOR],
                locally_adapted_roles=[ModelRole.SUPPORT_CHECKER, ModelRole.TOKEN_COUNTER],
            ),
            model_digest=_DIGEST_A,
        )
        local_b = local_a.model_copy(update={"digest": _DIGEST_B})
        await repo.save_model(local_b)
        after_drift = await repo.get_model(local_a.model_id)
        assert after_drift.verified_roles == []
        assert set(after_drift.locally_adapted_roles) == {
            ModelRole.SUPPORT_CHECKER,
            ModelRole.TOKEN_COUNTER,
        }

        # 3. Local unresolved model still loses verified_roles on rediscovery.
        local_unres = ModelRef(
            model_id="ollama-local:unres",
            runtime_target_id="ollama-local",
            exact_tag="unres:latest",
            installed=Presence.PRESENT,
            downloaded=Presence.PRESENT,
            identity_status="unresolved",
            digest=None,
        )
        await repo.save_model(local_unres)
        await repo.save_verification(
            ModelVerification(
                model_id=local_unres.model_id,
                target_id="ollama-local",
                verified_roles=[ModelRole.GENERATOR],
                locally_adapted_roles=[ModelRole.TOKEN_COUNTER],
            ),
            model_digest=None,
        )
        await repo.save_model(local_unres)
        after_unres = await repo.get_model(local_unres.model_id)
        assert after_unres.verified_roles == []
        assert after_unres.locally_adapted_roles == [ModelRole.TOKEN_COUNTER]
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 13. B-P1-32: SQLiteJobRepository UTC timestamp normalization in _iso & leases
# ---------------------------------------------------------------------------


async def test_b_p1_32_iso_and_job_leases_handle_offsets_and_z_suffixes(
    tmp_path: Path,
) -> None:
    tz_plus8 = timezone(timedelta(hours=8))
    dt_plus8 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=tz_plus8)
    assert _iso(dt_plus8) == "2026-06-01T02:00:00.000000Z"
    assert _iso("2026-06-01T02:00:00Z") == "2026-06-01T02:00:00.000000Z"
    assert _iso("2026-06-01T10:00:00+08:00") == "2026-06-01T02:00:00.000000Z"

    store = await _open_store(tmp_path / "qa.sqlite3")
    try:
        jobs = SQLiteJobRepository(store)
        now = utc_now()

        # Expired 1 hour ago in UTC, expressed in +08:00 (lexicographically > UTC if unnormalized).
        expired_plus8 = (now - timedelta(hours=1)).astimezone(tz_plus8)
        j1 = await jobs.enqueue(JobCommand(kind=JobKind.IMPORT, payload={}), "job-offset")
        claimed1 = await jobs.claim(JobKind.IMPORT.value, "w1", expired_plus8)
        assert claimed1 is not None

        assert await jobs.renew_lease(j1.job_id, "w1", now + timedelta(minutes=5)) is False
        with pytest.raises(Conflict, match="lease lost or expired"):
            await jobs.update_with_event(
                claimed1.model_copy(update={"state": JobState.SUCCEEDED}),
                claimed1.revision,
                JobEvent(job_id=j1.job_id, seq=1, event="job.completed"),
                worker_id="w1",
            )
        recovered1 = await jobs.recover(now)
        assert [j.job_id for j in recovered1] == [j1.job_id]
        assert (await jobs.get(j1.job_id)).state == JobState.QUEUED

        # Z-suffixed lease without microseconds, expired 1 second ago.
        j2 = await jobs.enqueue(JobCommand(kind=JobKind.MODEL_VERIFY, payload={}), "job-z")
        expired_z = (now - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        claimed2 = await jobs.claim(JobKind.MODEL_VERIFY.value, "w2", expired_z)
        assert claimed2 is not None
        # Also verify raw legacy unnormalized DB value is still recovered properly.
        await store.execute(
            "UPDATE jobs SET lease_until = ? WHERE job_id = ?", (expired_z, j2.job_id)
        )
        assert await jobs.renew_lease(j2.job_id, "w2", now + timedelta(minutes=5)) is False
        recovered2 = await jobs.recover(now)
        assert [j.job_id for j in recovered2] == [j2.job_id]
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 14. B-P2-18: SQLiteConversationRepository.find_idempotent scoping
# ---------------------------------------------------------------------------


async def test_b_p2_18_find_idempotent_filters_by_session_id_and_operation(
    tmp_path: Path,
) -> None:
    store = await _open_store(tmp_path / "qa.sqlite3")
    try:
        repo = SQLiteConversationRepository(store)
        for sid in ("s1", "s2"):
            await repo.create_session(
                Session(
                    session_id=sid,
                    principal_id="p1",
                    selection=AutoSelection(),
                    scope_revision=1,
                    history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
                    inference=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                    inference_revision=1,
                )
            )
        inference = EffectiveInference(
            selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
            profile_revision="r1",
            source="request",
        )
        a1 = await repo.accept_answer(
            "s1", SubmitAnswer(question="q1"), AutoSelection(), 1, inference, 1, "same-key", "h1"
        )
        a2 = await repo.accept_answer(
            "s2", SubmitAnswer(question="q2"), AutoSelection(), 1, inference, 1, "same-key", "h2"
        )

        # Session-scoped lookup returns the exact session's answer without colliding.
        found_s1 = await repo.find_idempotent("p1", "answer", "same-key", session_id="s1")
        found_s2 = await repo.find_idempotent("p1", "answer", "same-key", session_id="s2")
        assert found_s1 is not None and found_s1.answer_id == a1.answer_id
        assert found_s2 is not None and found_s2.answer_id == a2.answer_id
        assert await repo.find_idempotent("p1", "answer", "same-key", session_id="s3") is None

        # Backwards-compatible 3-arg call (POST /v1/ask with session_id=None) still works.
        found_any = await repo.find_idempotent("p1", "answer", "same-key")
        assert found_any is not None and found_any.answer_id == a1.answer_id

        # Unknown operation does not collide with answer rows.
        assert await repo.find_idempotent("p1", "other_op", "same-key", session_id="s1") is None
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 15. B-P2-19: SQLiteQARepository.list & SQLiteFeedbackRepository.list_issues limit
# ---------------------------------------------------------------------------


async def test_b_p2_19_qa_and_feedback_list_reject_non_positive_limit(
    tmp_path: Path,
) -> None:
    store = await _open_store(tmp_path / "qa.sqlite3")
    try:
        qa_repo = SQLiteQARepository(store)
        fb_repo = SQLiteFeedbackRepository(store)
        for bad_limit in (0, -1, -2):
            with pytest.raises(ValueError, match="limit must be positive"):
                await qa_repo.list("kb1", limit=bad_limit)
            with pytest.raises(ValueError, match="limit must be positive"):
                await fb_repo.list_issues(SimpleNamespace(limit=bad_limit))
    finally:
        await store.close()


async def test_w4c_sqlite_orphan_task_spawned_inside_released_savepoint_no_deadlock(
    tmp_path: Path,
) -> None:
    store = await _open_store(tmp_path / "qa_orphan_sp.sqlite3")
    try:
        knowledge = SQLiteKnowledgeRepository(store)
        ready = asyncio.Event()

        async def orphan_child() -> str:
            await ready.wait()
            async with store.transaction():
                await knowledge.create(
                    KnowledgeBase(
                        kb_id="kb_orphan",
                        name="Orphan",
                        etag="e1",
                        updated_at=utc_now(),
                    )
                )
            return "ok"

        async with store.transaction():
            async with store.transaction():
                task = asyncio.create_task(orphan_child())
            # Inner savepoint is now released while outer tx is still open.
            ready.set()
            result = await asyncio.wait_for(task, timeout=2.0)
            assert result == "ok"

        saved = await knowledge.get("kb_orphan")
        assert saved.kb_id == "kb_orphan"
    finally:
        await store.close()
