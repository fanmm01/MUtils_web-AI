"""P3-A1 conflict short fix: real SQLite + API + worker, three strategies.

Each case drives the public HTTP surface against a migrated temporary database:
a source/manual conflict is previewed with server-derived details, resolved with
one explicit decision, applied and executed by the real import pipeline. The
tests assert the durable outcome (document revisions, snapshot contents, active
pointer) rather than the fake contract surface the Gate already covers.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from qa_infrastructure.repositories import SQLiteImportResolutionRepository
from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import ChunkingSettings, Settings


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _bytes(env: SourceEnv, name: str) -> bytes:
    return (env.root / name).read_bytes()


def _write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    # No newline translation: digests below are computed from the same bytes on
    # every platform, instead of depending on Windows CRLF rewriting.
    path.write_bytes(text.encode("utf-8"))


class SourceEnv:
    def __init__(self, client: TestClient, root: Path) -> None:
        self.client = client
        self.root = root

    def create_kb(self, name: str = "conflict") -> str:
        response = self.client.post("/v1/kbs", json={"name": name, "description": ""})
        assert response.status_code == 201, response.text
        return response.json()["kb_id"]

    def create_source(self, kb_id: str, root_id: str = "root1") -> dict:
        response = self.client.post(
            f"/v1/kbs/{kb_id}/sources",
            json={
                "source_id": "src1", "kb_id": kb_id, "kind": "local_root",
                "root_id": root_id, "display_name": "corpus", "revision": "r1",
            },
        )
        assert response.status_code == 201, response.text
        return response.json()

    def manifest(self) -> dict:
        response = self.client.post("/v1/source-roots/root1/scan")
        assert response.status_code == 202, response.text
        return response.json()

    def preview(self, kb_id: str, mode: str = "merge") -> dict:
        response = self.client.post(
            f"/v1/kbs/{kb_id}/imports/preview",
            json={"kb_id": kb_id, "source_id": "src1", "mode": mode},
        )
        assert response.status_code == 202, response.text
        return response.json()

    def apply(self, kb_id: str, preview_hash: str, **extra: object) -> dict:
        body = {
            "kb_id": kb_id, "source_id": "src1",
            "expected_preview_hash": preview_hash, **extra,
        }
        response = self.client.post(f"/v1/kbs/{kb_id}/imports", json=body)
        assert response.status_code == 202, response.text
        return response.json()

    def import_and_publish(self, kb_id: str, mode: str = "merge") -> dict:
        preview = self.preview(kb_id, mode)
        receipt = self.apply(kb_id, preview["preview_hash"])
        self.run_worker()
        job = self.client.get(f"/v1/jobs/{receipt['job_id']}").json()
        assert job["state"] == "succeeded", job
        version_id = job["result_version_id"]
        # §3.2.1: the worker publishes a completed import itself; the CAS replay
        # below is an idempotent no-op that still returns the snapshot.
        active = self.client.get(f"/v1/kbs/{kb_id}").json()["active_version_id"]
        assert active == version_id
        published = self.client.post(
            f"/v1/versions/{version_id}/publish",
            json={"expected_active_version_id": active},
        )
        assert published.status_code == 200, published.text
        return {
            "preview": preview, "job": job, "version_id": version_id,
            "snapshot": published.json(),
        }

    def run_worker(self) -> None:
        """Execute queued jobs through the real ImportService.execute path."""
        import asyncio

        from qa_service.worker import run_once

        container = self.client.app.state.container

        async def drain() -> None:
            for _ in range(5):
                if await run_once(container) is None:
                    return

        asyncio.run(drain())

    def document(self, document_id: str) -> dict:
        response = self.client.get(f"/v1/documents/{document_id}")
        assert response.status_code == 200, response.text
        return response.json()

    def documents(self, kb_id: str) -> list[dict]:
        response = self.client.get(f"/v1/kbs/{kb_id}/documents")
        assert response.status_code == 200, response.text
        return response.json()["items"]

    def chunks(self, kb_id: str, version_id: str) -> list[str]:
        """Read the sealed snapshot through the same store the API wrote."""
        import asyncio

        from qa_infrastructure.snapshots import FileSnapshotStore

        store = FileSnapshotStore(self.client.app.state.container.settings.data_dir / "snapshots")
        return [chunk.text for chunk in asyncio.run(store.load_all_chunks(kb_id, version_id))]


@pytest.fixture()
def env(tmp_path: Path) -> SourceEnv:
    database = tmp_path / "var" / "qa.sqlite3"
    import asyncio

    asyncio.run(SQLiteStore(database).migrate("head"))
    root = tmp_path / "corpus"
    root.mkdir()
    settings = Settings(
        mode="operational",
        data_dir=tmp_path / "var",
        source_roots={"root1": root},
        chunking=ChunkingSettings(target_tokens=120, overlap_tokens=20),
    )
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        yield SourceEnv(client, root)


def _edited_document(env: SourceEnv, kb_id: str, text: str) -> tuple[str, dict]:
    """First import, then a manual edit that conflicts with changed source bytes."""
    first = env.import_and_publish(kb_id)
    document_id = next(iter(first["snapshot"]["document_revisions"]))
    detail = env.document(document_id)
    edited = env.client.patch(
        f"/v1/documents/{document_id}",
        json={
            "kb_id": kb_id, "title": "manual", "text": text,
            # A draft: the manual bytes must not move the active pointer before
            # the conflicting import is resolved and applied (§3.2.1 staging).
            "stage": True,
            "expected_revision_id": detail["document"]["latest_revision_id"],
        },
    )
    assert edited.status_code == 200, edited.text
    return document_id, env.document(document_id)


def _resolution_body(
    kb_id: str, preview: dict, detail: dict, strategy: str, active: str | None
) -> dict:
    conflict = preview["conflict_details"][0]
    assert conflict["manual_revision_id"] == detail["document"]["latest_revision_id"]
    return {
        "kb_id": kb_id,
        "source_id": "src1",
        "preview_id": preview["preview_id"],
        "expected_preview_hash": preview["preview_hash"],
        "expected_active_version_id": active,
        "decisions": [{"strategy": strategy, **conflict}],
    }


def _active_version(env: SourceEnv, kb_id: str) -> str | None:
    return env.client.get(f"/v1/kbs/{kb_id}").json()["active_version_id"]


def test_preview_reports_server_derived_conflict_details(env: SourceEnv) -> None:
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    env.import_and_publish(kb_id)
    document_id = next(iter(env.documents(kb_id)))["document_id"]
    detail = env.document(document_id)
    env.client.patch(
        f"/v1/documents/{document_id}",
        json={
            "kb_id": kb_id, "title": "manual", "text": "manual version\n",
            "stage": True,
"expected_revision_id": detail["document"]["latest_revision_id"],
        },
    )
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)

    assert preview["conflicts"] == ["a.md"]
    assert len(preview["conflict_details"]) == 1
    conflict = preview["conflict_details"][0]
    assert conflict["relative_path"] == "a.md"
    assert conflict["document_id"] == document_id
    assert conflict["source_baseline_digest"] == _sha(b"source version one\n")
    assert conflict["incoming_source_digest"] == _sha(_bytes(env, "a.md"))
    assert conflict["manual_revision_id"] != conflict["source_baseline_revision_id"]
    # A legacy apply without a decision still fails closed.
    refused = env.client.post(
        f"/v1/kbs/{kb_id}/imports",
        json={
            "kb_id": kb_id, "source_id": "src1",
            "expected_preview_hash": preview["preview_hash"],
        },
    )
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "CONFLICT"


def test_keep_manual_preserves_the_manual_revision_and_records_divergence(
    env: SourceEnv,
) -> None:
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    first = env.import_and_publish(kb_id)
    document_id = next(iter(first["snapshot"]["document_revisions"]))
    detail = env.document(document_id)
    env.client.patch(
        f"/v1/documents/{document_id}",
        json={
            "kb_id": kb_id, "title": "manual", "text": "kept manual text\n",
            "stage": True,
"expected_revision_id": detail["document"]["latest_revision_id"],
        },
    )
    manual = env.document(document_id)
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)
    body = _resolution_body(kb_id, preview, manual, "keep_manual", _active_version(env, kb_id))
    resolved = env.client.post(
        f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
        json=body, headers={"Idempotency-Key": "keep-1"},
    )
    assert resolved.status_code == 200, resolved.text
    resolution = resolved.json()
    assert resolution["decisions"][0]["strategy"] == "keep_manual"

    receipt = env.apply(
        kb_id, preview["preview_hash"], resolution_id=resolution["resolution_id"]
    )
    env.run_worker()
    job = env.client.get(f"/v1/jobs/{receipt['job_id']}").json()
    assert job["state"] == "succeeded", job
    version_id = job["result_version_id"]
    env.client.post(
        f"/v1/versions/{version_id}/publish",
        json={"expected_active_version_id": _active_version(env, kb_id)},
    )

    after = env.document(document_id)
    assert after["revision"]["normalized_text"] == "kept manual text\n"
    assert after["revision"]["revision_id"] == manual["document"]["latest_revision_id"]
    chunks = env.chunks(kb_id, version_id)
    assert any("kept manual text" in text for text in chunks)
    assert not any("source version two" in text for text in chunks)

    import asyncio

    store = SQLiteStore(env.client.app.state.container.settings.data_dir / "qa.sqlite3")
    asyncio.run(store.open())
    try:
        divergences = asyncio.run(
            SQLiteImportResolutionRepository(store).divergences("src1")
        )
    finally:
        asyncio.run(store.close())
    assert divergences["a.md"]["source_digest"] == _sha(_bytes(env, "a.md"))
    assert divergences["a.md"]["manual_revision_id"] == after["revision"]["revision_id"]


def test_keep_manual_divergence_does_not_let_a_later_import_overwrite_manual(
    env: SourceEnv,
) -> None:
    """After ``keep_manual``, re-previewing the same source bytes must not
    quietly apply the source revision over the manual one.

    This is the data-loss path behind the divergence record: the previous gate
    only proves the first decision. A second preview/apply of the identical
    source file must either stay conflict-free without writing the source, or
    ask for a fresh decision — never overwrite silently.
    """
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    env.import_and_publish(kb_id)
    document_id = next(iter(env.documents(kb_id)))["document_id"]
    detail = env.document(document_id)
    env.client.patch(
        f"/v1/documents/{document_id}",
        json={
            "kb_id": kb_id, "title": "manual", "text": "kept manual text\n",
            "stage": True,
"expected_revision_id": detail["document"]["latest_revision_id"],
        },
    )
    manual = env.document(document_id)
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)
    body = _resolution_body(kb_id, preview, manual, "keep_manual", _active_version(env, kb_id))
    resolution = env.client.post(
        f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
        json=body, headers={"Idempotency-Key": "keep-again-1"},
    ).json()
    receipt = env.apply(
        kb_id, preview["preview_hash"], resolution_id=resolution["resolution_id"]
    )
    env.run_worker()
    job = env.client.get(f"/v1/jobs/{receipt['job_id']}").json()
    assert job["state"] == "succeeded", job
    first_version = job["result_version_id"]
    env.client.post(
        f"/v1/versions/{first_version}/publish",
        json={"expected_active_version_id": _active_version(env, kb_id)},
    )
    assert env.document(document_id)["revision"]["normalized_text"] == "kept manual text\n"

    # The source bytes did not change since the kept decision, so no new
    # conflict is required; the import must still preserve the manual copy.
    second_preview = env.preview(kb_id)
    second = env.apply(kb_id, second_preview["preview_hash"])
    env.run_worker()
    second_job = env.client.get(f"/v1/jobs/{second['job_id']}").json()
    assert second_job["state"] == "succeeded", second_job
    second_version = second_job["result_version_id"]
    env.client.post(
        f"/v1/versions/{second_version}/publish",
        json={"expected_active_version_id": _active_version(env, kb_id)},
    )
    assert env.document(document_id)["revision"]["normalized_text"] == "kept manual text\n", (
        "a later import silently replaced the kept manual revision"
    )
    chunks = env.chunks(kb_id, second_version)
    assert any("kept manual text" in text for text in chunks)
    assert not any("source version two" in text for text in chunks)


def test_keep_manual_then_new_source_bytes_requires_a_new_decision(
    env: SourceEnv,
) -> None:
    """New source bytes invalidate the old ``keep_manual`` acknowledgement."""
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    env.import_and_publish(kb_id)
    document_id = next(iter(env.documents(kb_id)))["document_id"]
    detail = env.document(document_id)
    env.client.patch(
        f"/v1/documents/{document_id}",
        json={
            "kb_id": kb_id, "title": "manual", "text": "kept manual text\n",
            "stage": True,
"expected_revision_id": detail["document"]["latest_revision_id"],
        },
    )
    manual = env.document(document_id)
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)
    body = _resolution_body(kb_id, preview, manual, "keep_manual", _active_version(env, kb_id))
    resolution = env.client.post(
        f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
        json=body, headers={"Idempotency-Key": "keep-new-1"},
    ).json()
    receipt = env.apply(
        kb_id, preview["preview_hash"], resolution_id=resolution["resolution_id"]
    )
    env.run_worker()
    job = env.client.get(f"/v1/jobs/{receipt['job_id']}").json()
    assert job["state"] == "succeeded", job
    env.client.post(
        f"/v1/versions/{job['result_version_id']}/publish",
        json={"expected_active_version_id": _active_version(env, kb_id)},
    )

    _write(env.root, "a.md", "source version three\n")
    third_preview = env.preview(kb_id)
    assert third_preview["conflicts"] == ["a.md"], (
        "new source bytes after a kept decision must ask for a fresh decision"
    )
    refused = env.client.post(
        f"/v1/kbs/{kb_id}/imports",
        json={
            "kb_id": kb_id, "source_id": "src1",
            "expected_preview_hash": third_preview["preview_hash"],
        },
    )
    assert refused.status_code == 409
    assert env.document(document_id)["revision"]["normalized_text"] == "kept manual text\n"


def test_use_source_restores_the_source_revision_and_keeps_history(
    env: SourceEnv,
) -> None:
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    document_id, manual = _edited_document(env, kb_id, "manual text\n")
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)
    body = _resolution_body(kb_id, preview, manual, "use_source", _active_version(env, kb_id))
    resolved = env.client.post(
        f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
        json=body, headers={"Idempotency-Key": "use-1"},
    )
    assert resolved.status_code == 200, resolved.text
    receipt = env.apply(
        kb_id, preview["preview_hash"], resolution_id=resolved.json()["resolution_id"]
    )
    env.run_worker()
    job = env.client.get(f"/v1/jobs/{receipt['job_id']}").json()
    assert job["state"] == "succeeded", job
    version_id = job["result_version_id"]

    after = env.document(document_id)
    assert after["revision"]["normalized_text"].strip() == "source version two"
    assert after["revision"]["source_id"] == "src1"
    # The manual revision stays readable as history for old citations.
    history = env.client.get(
        f"/v1/documents/{document_id}?revision_id="
        f"{manual['document']['latest_revision_id']}"
    )
    assert history.status_code == 200, history.text
    assert history.json()["revision"]["normalized_text"] == "manual text\n"
    assert any("source version two" in text for text in env.chunks(kb_id, version_id))


def test_fork_document_creates_a_standalone_manual_copy(env: SourceEnv) -> None:
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    document_id, manual = _edited_document(env, kb_id, "forked manual text\n")
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)
    body = _resolution_body(kb_id, preview, manual, "fork_document", _active_version(env, kb_id))
    resolved = env.client.post(
        f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
        json=body, headers={"Idempotency-Key": "fork-1"},
    )
    assert resolved.status_code == 200, resolved.text
    receipt = env.apply(
        kb_id, preview["preview_hash"], resolution_id=resolved.json()["resolution_id"]
    )
    env.run_worker()
    job = env.client.get(f"/v1/jobs/{receipt['job_id']}").json()
    assert job["state"] == "succeeded", job
    version_id = job["result_version_id"]
    snapshot = env.client.get(f"/v1/versions/{version_id}").json()

    # The source path is source-owned again; a separate document keeps the fork.
    source_document = env.document(document_id)
    assert source_document["revision"]["normalized_text"].strip() == "source version two"
    forks = [
        item for item in env.documents(kb_id)
        if item["document_id"] != document_id
    ]
    assert len(forks) == 1
    forked = env.document(forks[0]["document_id"])
    assert forked["revision"]["normalized_text"] == "forked manual text\n"
    assert forked["revision"]["source_id"] is None
    assert forked["revision"]["relative_path"] is None
    assert set(snapshot["document_revisions"]) == {
        document_id, forks[0]["document_id"]
    }
    chunks = env.chunks(kb_id, version_id)
    assert any("source version two" in text for text in chunks)
    assert any("forked manual text" in text for text in chunks)


def test_resolve_is_idempotent_and_rejects_a_changed_body(env: SourceEnv) -> None:
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    _document_id, manual = _edited_document(env, kb_id, "manual text\n")
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)
    body = _resolution_body(kb_id, preview, manual, "keep_manual", _active_version(env, kb_id))
    url = f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve"

    first = env.client.post(url, json=body, headers={"Idempotency-Key": "same"})
    replay = env.client.post(url, json=body, headers={"Idempotency-Key": "same"})
    assert first.status_code == replay.status_code == 200
    assert first.json()["resolution_id"] == replay.json()["resolution_id"]

    changed = {
        **body,
        "decisions": [{**body["decisions"][0], "strategy": "use_source"}],
    }
    conflict = env.client.post(url, json=changed, headers={"Idempotency-Key": "same"})
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "CONFLICT"

    # A decision that no longer matches the live manual revision is refused.
    stale = env.client.post(
        url, json=body, headers={"Idempotency-Key": "stale-key"}
    )
    assert stale.status_code == 200  # the same current body is still valid
    env.client.patch(
        f"/v1/documents/{_document_id}",
        json={
            "kb_id": kb_id, "title": "again", "text": "later manual edit\n",
            "stage": True,
"expected_revision_id": manual["document"]["latest_revision_id"],
        },
    )
    drift = env.client.post(
        url, json=body, headers={"Idempotency-Key": "drift-key"}
    )
    assert drift.status_code == 409
    assert drift.json()["error"]["code"] == "CONFLICT"


def test_resolve_requires_management_permission(env: SourceEnv) -> None:
    from qa_contracts.operations import Principal
    from qa_service.deps import get_principal

    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    _document_id, manual = _edited_document(env, kb_id, "manual text\n")
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)
    body = _resolution_body(kb_id, preview, manual, "keep_manual", _active_version(env, kb_id))

    app = env.client.app
    app.dependency_overrides[get_principal] = lambda: Principal(principal_id="reader")
    try:
        denied = env.client.post(
            f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
            json=body, headers={"Idempotency-Key": "denied"},
        )
    finally:
        app.dependency_overrides.clear()
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "PERMISSION_DENIED"


def test_expired_resolution_cannot_be_applied(env: SourceEnv) -> None:
    import asyncio
    from datetime import timedelta

    from qa_contracts.base import utc_now

    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    _document_id, manual = _edited_document(env, kb_id, "manual text\n")
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)
    body = _resolution_body(kb_id, preview, manual, "use_source", _active_version(env, kb_id))
    resolved = env.client.post(
        f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
        json=body, headers={"Idempotency-Key": "expire"},
    )
    assert resolved.status_code == 200, resolved.text
    resolution_id = resolved.json()["resolution_id"]

    store = SQLiteStore(env.client.app.state.container.settings.data_dir / "qa.sqlite3")

    async def expire() -> None:
        await store.open()
        try:
            await store.execute(
                "UPDATE import_resolutions SET expires_at = ? WHERE resolution_id = ?",
                ((utc_now() - timedelta(minutes=1)).isoformat(), resolution_id),
            )
        finally:
            await store.close()

    asyncio.run(expire())
    refused = env.client.post(
        f"/v1/kbs/{kb_id}/imports",
        json={
            "kb_id": kb_id, "source_id": "src1",
            "expected_preview_hash": preview["preview_hash"],
            "resolution_id": resolution_id,
        },
    )
    assert refused.status_code == 409
    assert "resolution" in refused.json()["error"]["message"]


def test_worker_rejects_a_manual_edit_after_resolution(env: SourceEnv) -> None:
    """The last line of defence: decisions are re-checked inside the transaction."""
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    document_id, manual = _edited_document(env, kb_id, "manual text\n")
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)
    active_before_race = _active_version(env, kb_id)
    body = _resolution_body(kb_id, preview, manual, "use_source", active_before_race)
    resolved = env.client.post(
        f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
        json=body, headers={"Idempotency-Key": "race"},
    )
    assert resolved.status_code == 200, resolved.text
    receipt = env.apply(
        kb_id, preview["preview_hash"], resolution_id=resolved.json()["resolution_id"]
    )
    # A concurrent manual edit lands after apply but before the worker commits.
    raced = env.client.patch(
        f"/v1/documents/{document_id}",
        json={
            "kb_id": kb_id, "title": "raced", "text": "raced manual text\n",
            "stage": True,
"expected_revision_id": manual["document"]["latest_revision_id"],
        },
    )
    assert raced.status_code == 200, raced.text
    env.run_worker()
    job = env.client.get(f"/v1/jobs/{receipt['job_id']}").json()
    assert job["state"] == "failed", job
    assert job["error_code"] == "CONFLICT"
    assert env.document(document_id)["revision"]["normalized_text"] == "raced manual text\n"
    assert _active_version(env, kb_id) == active_before_race


def test_access_scope_cannot_be_forged_through_the_request_body(env: SourceEnv) -> None:
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    _document_id, manual = _edited_document(env, kb_id, "manual text\n")
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)
    body = _resolution_body(kb_id, preview, manual, "keep_manual", _active_version(env, kb_id))
    body.update(manual)
    body["principal_id"] = "intruder"
    response = env.client.post(
        f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
        json=body, headers={"Idempotency-Key": "forged"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"


def test_resolution_from_another_base_is_refused(env: SourceEnv) -> None:
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    _document_id, manual = _edited_document(env, kb_id, "manual text\n")
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)
    body = _resolution_body(kb_id, preview, manual, "keep_manual", _active_version(env, kb_id))
    resolved = env.client.post(
        f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
        json=body, headers={"Idempotency-Key": "cross"},
    )
    assert resolved.status_code == 200, resolved.text
    other = env.create_kb("other")
    # Reusing kb_id's source_id on another KB is rejected before scanning disk.
    wrong_source = env.client.post(
        f"/v1/kbs/{other}/imports",
        json={
            "kb_id": other, "source_id": "src1",
            "expected_preview_hash": preview["preview_hash"],
            "resolution_id": resolved.json()["resolution_id"],
        },
    )
    assert wrong_source.status_code == 422

    # Even with its own valid source and preview, another KB cannot apply kb_id's resolution.
    other_src = env.client.post(
        f"/v1/kbs/{other}/sources",
        json={
            "source_id": "src2", "kb_id": other, "kind": "local_root",
            "root_id": "root1", "display_name": "other corpus", "revision": "r1",
        },
    )
    assert other_src.status_code == 201, other_src.text
    other_preview = env.client.post(
        f"/v1/kbs/{other}/imports/preview",
        json={"kb_id": other, "source_id": "src2", "mode": "merge"},
    )
    assert other_preview.status_code == 202, other_preview.text
    response = env.client.post(
        f"/v1/kbs/{other}/imports",
        json={
            "kb_id": other, "source_id": "src2",
            "expected_preview_hash": other_preview.json()["preview_hash"],
            "resolution_id": resolved.json()["resolution_id"],
        },
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "PERMISSION_DENIED"


def test_failed_resolution_does_not_advance_or_create_a_snapshot(env: SourceEnv) -> None:
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    first = env.import_and_publish(kb_id)
    _document_id, manual = _edited_document(env, kb_id, "manual text\n")
    before = env.client.get(f"/v1/kbs/{kb_id}/versions").json()
    active_before = _active_version(env, kb_id)
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)
    body = _resolution_body(kb_id, preview, manual, "use_source", _active_version(env, kb_id))
    resolved = env.client.post(
        f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
        json=body, headers={"Idempotency-Key": "atomic"},
    )
    assert resolved.status_code == 200, resolved.text
    # Remove the bytes so the confirmed file set can no longer be verified.
    (env.root / "a.md").unlink()
    refused = env.client.post(
        f"/v1/kbs/{kb_id}/imports",
        json={
            "kb_id": kb_id, "source_id": "src1",
            "expected_preview_hash": preview["preview_hash"],
            "resolution_id": resolved.json()["resolution_id"],
        },
    )
    assert refused.status_code in {409, 503}, refused.text
    assert env.client.get(f"/v1/kbs/{kb_id}/versions").json() == before
    assert _active_version(env, kb_id) == active_before == first["version_id"]
    assert env.document(_document_id)["revision"]["normalized_text"] == "manual text\n"


def test_publish_after_resolution_before_worker_start_is_a_conflict(
    env: SourceEnv,
) -> None:
    """The resolved ``expected_active_version_id`` stays pinned until commit.

    A publish after the confirmed apply but before the worker starts must make
    the decision stale; otherwise the worker would silently parent its snapshot
    on a version the operator never saw.
    """
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    env.import_and_publish(kb_id)
    document_id, manual = _edited_document(env, kb_id, "manual text\n")
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)
    resolved_active = _active_version(env, kb_id)
    body = _resolution_body(kb_id, preview, manual, "use_source", resolved_active)
    resolved = env.client.post(
        f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
        json=body, headers={"Idempotency-Key": "publish-race"},
    )
    assert resolved.status_code == 200, resolved.text
    receipt = env.apply(
        kb_id, preview["preview_hash"], resolution_id=resolved.json()["resolution_id"]
    )

    # Someone else publishes a different READY version before the worker runs.
    import asyncio

    from kb_management.indexing import BuildRequest, IndexBuilder

    async def other_publish() -> str:
        services = await _services(env.client.app.state.container)
        container = env.client.app.state.container
        builder = IndexBuilder(
            knowledge=container.knowledge,
            sources=container.sources,
            content=container.content,
            snapshots=container.snapshots,
            files=container.snapshot_files,
            parser=services.parser,
            splitter=__import__(
                "kb_management.chunking", fromlist=["Chunker"]
            ).Chunker(),
            keyword_writer=__import__(
                "qa_infrastructure.indexes", fromlist=["BM25Index"]
            ).BM25Index(container.settings.data_dir / "indexes"),
            chunk_profile=__import__(
                "qa_contracts.knowledge", fromlist=["ChunkProfile"]
            ).ChunkProfile(target_tokens=120, overlap_tokens=20),
            store=container.store,
            qa_pairs=container.qa_pairs,
        )
        outcome = await builder.build(BuildRequest(kb_id=kb_id))
        assert outcome.snapshot is not None
        return outcome.snapshot.version_id

    other_version = asyncio.run(other_publish())
    published = env.client.post(
        "/v1/versions/" + other_version + "/publish",
        json={"expected_active_version_id": resolved_active},
    )
    assert published.status_code == 200, published.text

    env.run_worker()
    job = env.client.get(f"/v1/jobs/{receipt['job_id']}").json()
    assert job["state"] == "failed", job
    assert job["error_code"] == "CONFLICT"
    assert _active_version(env, kb_id) == other_version
    assert env.document(document_id)["revision"]["normalized_text"] == "manual text\n"


def test_access_scope_is_required_to_apply_a_resolution(env: SourceEnv) -> None:
    """A service caller with no server subject cannot use a stored resolution."""
    import asyncio

    from qa_contracts.errors import PermissionDenied

    container = env.client.app.state.container
    services = asyncio.run(_services(container))
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    _document_id, manual = _edited_document(env, kb_id, "manual text\n")
    _write(env.root, "a.md", "source version two\n")
    preview = env.preview(kb_id)

    async def attempt() -> None:
        from qa_contracts.knowledge import ImportRequest, Selection

        manifest = await services.imports.scan(
            await services.sources.get("src1"), Selection()
        )

        with pytest.raises(PermissionDenied):
            await services.imports.apply(
                ImportRequest(
                    kb_id=kb_id, source_id="src1",
                    expected_preview_hash=preview["preview_hash"],
                    resolution_id="res_anything",
                ),
                manifest,
            )

    asyncio.run(attempt())


def test_resolution_after_rollback_uses_the_restored_baseline(env: SourceEnv) -> None:
    """A decision resolved after a rollback must bind to the rolled-back source
    baseline, not the version that was active before the rollback."""
    kb_id = env.create_kb()
    env.create_source(kb_id)
    _write(env.root, "a.md", "source version one\n")
    first = env.import_and_publish(kb_id)
    _write(env.root, "a.md", "source version two\n")
    second = env.import_and_publish(kb_id)
    assert first["version_id"] != second["version_id"]

    rolled_back = env.client.post(
        f"/v1/kbs/{kb_id}/rollback",
        json={
            "target_version_id": first["version_id"],
            "expected_active_version_id": second["version_id"],
        },
    )
    assert rolled_back.status_code == 200, rolled_back.text
    assert _active_version(env, kb_id) == first["version_id"]

    document_id = next(iter(second["snapshot"]["document_revisions"]))
    detail = env.document(document_id)
    edited = env.client.patch(
        f"/v1/documents/{document_id}",
        json={
            "kb_id": kb_id, "title": "manual", "text": "manual after rollback\n",
            "stage": True,
"expected_revision_id": detail["document"]["latest_revision_id"],
        },
    )
    assert edited.status_code == 200, edited.text
    manual = env.document(document_id)
    _write(env.root, "a.md", "source version three\n")

    preview = env.preview(kb_id)
    conflict = preview["conflict_details"][0]
    # The baseline is the rolled-back version one, not the abandoned version two.
    assert conflict["source_baseline_digest"] == _sha(b"source version one\n")
    assert conflict["incoming_source_digest"] == _sha(_bytes(env, "a.md"))

    body = _resolution_body(
        kb_id, preview, manual, "use_source", _active_version(env, kb_id)
    )
    resolved = env.client.post(
        f"/v1/kbs/{kb_id}/imports/{preview['preview_id']}/resolve",
        json=body, headers={"Idempotency-Key": "rollback-use-source"},
    )
    assert resolved.status_code == 200, resolved.text
    receipt = env.apply(
        kb_id,
        preview["preview_hash"],
        resolution_id=resolved.json()["resolution_id"],
    )
    env.run_worker()
    job = env.client.get(f"/v1/jobs/{receipt['job_id']}").json()
    assert job["state"] == "succeeded", job
    published = env.client.post(
        f"/v1/versions/{job['result_version_id']}/publish",
        json={"expected_active_version_id": _active_version(env, kb_id)},
    )
    assert published.status_code == 200, published.text
    assert env.document(document_id)["revision"]["normalized_text"] == "source version three"


async def _services(container):  # type: ignore[no-untyped-def]
    from qa_service.business import services

    return await services(container)
