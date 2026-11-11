"""A1 HTTP integration: real API over a migrated temporary database.

The ``api`` fixture lives in ``tests/integration/conftest.py``: it migrates the
schema first and starts the app in ``operational`` mode.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi.testclient import TestClient


def _create_kb(client: TestClient, name: str = "产品") -> dict[str, object]:
    response = client.post("/v1/kbs", json={"name": name, "description": "测试库"})
    assert response.status_code == 201, response.text
    return response.json()


def _document(
    client: TestClient, kb_id: str, title: str, text: str, *, stage: bool = False
) -> dict[str, object]:
    response = client.post(
        f"/v1/kbs/{kb_id}/documents",
        json={"kb_id": kb_id, "title": title, "text": text, "stage": stage},
    )
    assert response.status_code == 202, response.text
    return response.json()


def test_health_and_capabilities_report_operational(api: TestClient) -> None:
    assert api.get("/healthz").json()["mode"] == "operational"
    body = api.get("/v1/capabilities").json()
    assert "knowledge" in body["implemented"]
    # Model catalog/profiles are implemented; runtime calls need a configured
    # endpoint and honestly report 503 without one (separate test).
    assert "models" in body["implemented"]
    assert "search" in body["implemented"]


def test_kb_crud_and_conflicts(api: TestClient) -> None:
    kb = _create_kb(api)
    assert kb["active_version_id"] is None
    listed = api.get("/v1/kbs").json()
    assert [item["kb_id"] for item in listed["items"]] == [kb["kb_id"]]

    updated = api.patch(
        f"/v1/kbs/{kb['kb_id']}?expected_etag={kb['etag']}",
        json={"name": "产品二部", "domain_tags": ["产品"]},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["name"] == "产品二部"
    stale = api.patch(
        f"/v1/kbs/{kb['kb_id']}?expected_etag={kb['etag']}", json={"name": "stale"}
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "CONFLICT"

    missing = api.get("/v1/kbs/kb_missing")
    assert missing.status_code == 404
    deleted = api.delete(f"/v1/kbs/{kb['kb_id']}")
    assert deleted.status_code == 202
    assert api.get(f"/v1/kbs/{kb['kb_id']}").status_code == 404


def test_cross_kb_patch_cannot_rehome_document_or_qa(api: TestClient) -> None:
    first = _create_kb(api, name="first")
    second = _create_kb(api, name="second")
    doc = _document(api, first["kb_id"], "manual", "original document")
    qa = api.post(
        f"/v1/kbs/{first['kb_id']}/qa-pairs",
        json={
            "kb_id": first["kb_id"], "question": "original question",
            "answer": "original answer",
        },
    )
    assert qa.status_code == 202, qa.text
    doc_before = api.get(f"/v1/documents/{doc['document_id']}").json()
    qa_id = qa.json()["document_id"]
    qa_before = api.get(f"/v1/qa-pairs/{qa_id}").json()
    versions_before = api.get(f"/v1/kbs/{second['kb_id']}/versions").json()

    bad_doc = api.patch(
        f"/v1/documents/{doc['document_id']}",
        json={
            "kb_id": second["kb_id"], "title": "stolen", "text": "wrong kb",
            "expected_revision_id": doc_before["revision"]["revision_id"],
        },
    )
    bad_qa = api.patch(
        f"/v1/qa-pairs/{qa_id}",
        json={
            "kb_id": second["kb_id"], "question": "stolen", "answer": "wrong kb",
            "expected_revision_id": qa_before["revision_id"],
        },
    )
    for rejected in (bad_doc, bad_qa):
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["error"]["code"] == "VALIDATION_FAILED"
    assert api.get(f"/v1/documents/{doc['document_id']}").json() == doc_before
    assert api.get(f"/v1/qa-pairs/{qa_id}").json() == qa_before
    assert api.get(f"/v1/kbs/{second['kb_id']}/versions").json() == versions_before
    assert api.get(f"/v1/kbs/{second['kb_id']}/documents").json()["items"] == []
    assert api.get(f"/v1/kbs/{second['kb_id']}/qa-pairs").json()["items"] == []


def test_source_patch_mints_revision_and_rejects_stale_token(api: TestClient) -> None:
    kb = _create_kb(api)
    created = api.post(
        f"/v1/kbs/{kb['kb_id']}/sources",
        json={
            "source_id": "src_revision", "kb_id": kb["kb_id"],
            "kind": "local_root", "root_id": "root1",
            "display_name": "old", "revision": "revision-1",
        },
    )
    assert created.status_code == 201, created.text
    body = {**created.json(), "display_name": "new"}
    updated = api.patch("/v1/sources/src_revision", json=body)
    assert updated.status_code == 200, updated.text
    assert updated.json()["revision"] != body["revision"]
    assert updated.json()["display_name"] == "new"
    stale = api.patch(
        "/v1/sources/src_revision", json={**body, "display_name": "stale"}
    )
    assert stale.status_code == 409, stale.text
    assert api.get("/v1/sources/src_revision").json() == updated.json()


def test_document_and_qa_crud(api: TestClient) -> None:
    kb = _create_kb(api)
    receipt = _document(api, kb["kb_id"], "手册", "第一版正文")
    document_id = receipt["document_id"]
    detail = api.get(f"/v1/documents/{document_id}").json()
    assert detail["revision"]["normalized_text"] == "第一版正文"

    revision_id = detail["document"]["latest_revision_id"]
    updated = api.patch(
        f"/v1/documents/{document_id}",
        json={
            "kb_id": kb["kb_id"], "title": "手册", "text": "第二版正文",
            "expected_revision_id": revision_id,
        },
    )
    assert updated.status_code == 200, updated.text
    assert api.get(f"/v1/documents/{document_id}").json()["revision"]["normalized_text"] == (
        "第二版正文"
    )
    stale = api.patch(
        f"/v1/documents/{document_id}",
        json={
            "kb_id": kb["kb_id"], "title": "手册", "text": "并发修改",
            "expected_revision_id": revision_id,
        },
    )
    assert stale.status_code == 409

    qa = api.post(
        f"/v1/kbs/{kb['kb_id']}/qa-pairs",
        json={"kb_id": kb["kb_id"], "question": "怎么安装？", "answer": "下载安装"},
    )
    assert qa.status_code == 202, qa.text
    pair = api.get(f"/v1/qa-pairs/{qa.json()['document_id']}").json()
    assert pair["question"] == "怎么安装？"
    removed = api.delete(
        f"/v1/qa-pairs/{pair['qa_id']}?expected_revision_id={pair['revision_id']}"
    )
    assert removed.status_code == 200, removed.text
    assert api.get(f"/v1/qa-pairs/{pair['qa_id']}").status_code == 404


def test_upload_import_publish_and_versions(api: TestClient, tmp_path: Path) -> None:
    kb = _create_kb(api)
    source = api.post(
        f"/v1/kbs/{kb['kb_id']}/sources",
        json={
            "source_id": "src_upload", "kb_id": kb["kb_id"], "kind": "upload",
            "display_name": "上传目录", "revision": "r1",
        },
    )
    assert source.status_code == 201, source.text

    payload = "# 安装\n\n先下载安装包。\n".encode()
    manifest = {
        "source_id": "src_upload",
        "files": [{
            "relative_path": "install.md",
            "digest": hashlib.sha256(payload).hexdigest(),
            "size": len(payload),
        }],
    }
    batch = api.post("/v1/uploads", json=manifest)
    assert batch.status_code == 202, batch.text
    batch_id = batch.json()["batch_id"]
    put = api.put(
        f"/v1/uploads/{batch_id}/files",
        params={"relative_path": "install.md"},
        content=payload,
    )
    assert put.status_code == 202, put.text
    completed = api.post(f"/v1/uploads/{batch_id}/complete")
    assert completed.status_code == 202, completed.text
    # Client uploads never claim full source coverage (§3.3), so they can never
    # authorize a mirror removal. The file list is still exactly what arrived.
    assert completed.json()["complete"] is False
    assert completed.json()["scan_scope"] == "partial"
    assert completed.json()["files"][0]["relative_path"] == "install.md"

    preview = api.post(
        f"/v1/kbs/{kb['kb_id']}/imports/preview",
        json={"kb_id": kb["kb_id"], "source_id": "src_upload"},
    )
    assert preview.status_code == 202, preview.text
    assert preview.json()["added"] == ["install.md"]
    applied = api.post(
        f"/v1/kbs/{kb['kb_id']}/imports",
        json={
            "kb_id": kb["kb_id"], "source_id": "src_upload",
            "expected_preview_hash": preview.json()["preview_hash"],
        },
    )
    assert applied.status_code == 202, applied.text
    job_id = applied.json()["job_id"]

    from qa_service.worker import run_once

    container = api.app.state.container
    import asyncio

    assert asyncio.run(run_once(container)) == job_id
    job = api.get(f"/v1/jobs/{job_id}").json()
    assert job["state"] == "succeeded", job
    version_id = job["result_version_id"]

    versions = api.get(f"/v1/kbs/{kb['kb_id']}/versions").json()
    assert [item["version_id"] for item in versions] == [version_id]
    # A confirmed import publishes its snapshot itself (§3.2.1); an operator
    # publish is only a redundant CAS-checked replay of the same pointer.
    published = api.post(
        f"/v1/versions/{version_id}/publish", json={"expected_active_version_id": version_id}
    )
    assert published.status_code == 200, published.text
    assert published.json()["state"] == "published"
    assert api.get(f"/v1/kbs/{kb['kb_id']}").json()["active_version_id"] == version_id

    diff = api.get(
        f"/v1/kbs/{kb['kb_id']}/version-diff",
        params={"left": version_id, "right": version_id},
    )
    assert diff.status_code == 200, diff.text
    assert diff.json()["added"] == []


def test_uploaded_bytes_must_match_the_manifest(api: TestClient) -> None:
    kb = _create_kb(api)
    api.post(
        f"/v1/kbs/{kb['kb_id']}/sources",
        json={
            "source_id": "src_bad", "kb_id": kb["kb_id"], "kind": "upload",
            "display_name": "坏上传", "revision": "r1",
        },
    )
    batch = api.post(
        "/v1/uploads",
        json={
            "source_id": "src_bad",
            "files": [{"relative_path": "x.md", "digest": "0" * 64, "size": 3}],
        },
    ).json()["batch_id"]
    response = api.put(
        f"/v1/uploads/{batch}/files",
        params={"relative_path": "x.md"},
        content=b"abc",
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"
    completed = api.post(f"/v1/uploads/{batch}/complete").json()
    assert completed["complete"] is False or completed["scan_status"] == "failed"


def test_unauthorized_upload_path_is_rejected(api: TestClient) -> None:
    kb = _create_kb(api)
    api.post(
        f"/v1/kbs/{kb['kb_id']}/sources",
        json={
            "source_id": "src_u", "kb_id": kb["kb_id"], "kind": "upload",
            "display_name": "u", "revision": "r1",
        },
    )
    batch = api.post(
        "/v1/uploads",
        json={"source_id": "src_u", "files": []},
    ).json()["batch_id"]
    rejected = api.put(
        f"/v1/uploads/{batch}/files",
        params={"relative_path": "../escape.md"},
        content=b"x",
    )
    assert rejected.status_code == 422


def test_job_events_and_cancel(api: TestClient) -> None:
    kb = _create_kb(api)
    api.post(
        f"/v1/kbs/{kb['kb_id']}/sources",
        json={
            "source_id": "src_j", "kb_id": kb["kb_id"], "kind": "upload",
            "display_name": "j", "revision": "r1",
        },
    )
    batch = api.post("/v1/uploads", json={"source_id": "src_j", "files": []}).json()
    api.post(f"/v1/uploads/{batch['batch_id']}/complete")
    preview = api.post(
        f"/v1/kbs/{kb['kb_id']}/imports/preview",
        json={"kb_id": kb["kb_id"], "source_id": "src_j"},
    ).json()
    applied = api.post(
        f"/v1/kbs/{kb['kb_id']}/imports",
        json={
            "kb_id": kb["kb_id"], "source_id": "src_j",
            "expected_preview_hash": preview["preview_hash"],
        },
    ).json()
    events = api.get(f"/v1/jobs/{applied['job_id']}/events").json()
    assert events == []
    cancelled = api.post(f"/v1/jobs/{applied['job_id']}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["state"] == "cancelled"
    replay = api.get(
        f"/v1/jobs/{applied['job_id']}/events", headers={"Last-Event-ID": "0"}
    ).json()
    assert [event["event"] for event in replay] == ["job.cancelled"]
    assert replay[0]["id"] == 1
    streamed = api.get(
        f"/v1/jobs/{applied['job_id']}/events",
        headers={"Last-Event-ID": "0", "Accept": "text/event-stream"},
    )
    assert streamed.status_code == 200
    assert "text/event-stream" in streamed.headers["content-type"]
    assert "id: 1" in streamed.text
    assert "event: job.cancelled" in streamed.text


def test_business_routes_still_501_for_unimplemented_areas(api: TestClient) -> None:
    preview = api.post(
        "/v1/knowledge-selection/preview",
        json={"question": "q", "selection": {"mode": "auto"}},
    )
    assert preview.status_code == 202, preview.text
    assert preview.json()["status"] == "no_match"
    # Without a configured runtime endpoint the model routes report 503, not a
    # fake empty catalog.
    models = api.get("/v1/models")
    assert models.status_code == 503
    assert models.json()["error"]["code"] == "PROVIDER_UNAVAILABLE"


def test_search_and_session_lifecycle_are_real(api: TestClient) -> None:
    search = api.post("/v1/search", json={"question": "q"})
    assert search.status_code == 200, search.text
    assert search.json()["hits"] == []

    created = api.post("/v1/sessions", json={})
    assert created.status_code == 201, created.text
    session = created.json()
    session_id = session["session_id"]
    assert session["scope_revision"] == 1
    assert session["inference_revision"] == 1

    got = api.get(f"/v1/sessions/{session_id}/selection")
    assert got.status_code == 200
    assert got.json()["selection"] == session["selection"]
    patched = api.patch(
        f"/v1/sessions/{session_id}/selection",
        json={
            "selection": {"mode": "auto", "max_kbs": 1},
            "expected_scope_revision": 1,
        },
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["scope_revision"] == 2
    stale = api.patch(
        f"/v1/sessions/{session_id}/selection",
        json={
            "selection": {"mode": "auto", "max_kbs": 1},
            "expected_scope_revision": 1,
        },
    )
    assert stale.status_code == 409

    history = api.get(f"/v1/sessions/{session_id}/history")
    assert history.status_code == 200
    assert history.json() == []

    inference = api.get(f"/v1/sessions/{session_id}/inference")
    assert inference.status_code == 200
    assert inference.json()["inference_revision"] == 1
    updated_inference = api.patch(
        f"/v1/sessions/{session_id}/inference",
        json={
            "inference": {"policy": "local_only"},
            "expected_inference_revision": 1,
        },
    )
    assert updated_inference.status_code == 200, updated_inference.text
    assert updated_inference.json()["inference_revision"] == 2
    stale_inference = api.patch(
        f"/v1/sessions/{session_id}/inference",
        json={
            "inference": {"policy": "local_only"},
            "expected_inference_revision": 1,
        },
    )
    assert stale_inference.status_code == 409


def test_feedback_and_issues_are_persisted(api: TestClient) -> None:
    import asyncio

    from qa_contracts.answers import Session, SubmitAnswer
    from qa_contracts.models import EffectiveInference, InferencePolicy, InferenceSelection
    from qa_contracts.selection import AutoSelection, HistoryPolicy

    container = api.app.state.container
    assert api.get("/v1/kbs").status_code == 200
    repository = container.conversations
    assert repository is not None
    session = asyncio.run(
        repository.create_session(
            Session(
                session_id="feedback-session",
                principal_id="local-operator",
                selection=AutoSelection(),
                scope_revision=1,
                history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
                inference=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                inference_revision=1,
            )
        )
    )
    answer = asyncio.run(
        repository.accept_answer(
            session.session_id,
            SubmitAnswer(question="未解决问题"),
            AutoSelection(),
            1,
            EffectiveInference(
                selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                profile_revision="profile-r1",
                source="request",
            ),
            1,
            "",
            "",
        )
    )
    feedback = api.post(
        f"/v1/answers/{answer.answer_id}/feedback",
        json={"rating": "dislike", "comment": "缺依据"},
    )
    assert feedback.status_code == 201, feedback.text
    issues = api.get("/v1/issues").json()
    assert len(issues) == 1
    assert issues[0]["answer_id"] == answer.answer_id
    issue_id = issues[0]["issue_id"]
    resolved = api.patch(
        f"/v1/issues/{issue_id}",
        json={"status": "resolved", "note": "补库后复核"},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "resolved"
    assert resolved.json()["revision"] == 1

    from qa_contracts.answers import AnswerAcceptedV2, AnswerRefusedData, AnswerRefusedV2

    asyncio.run(
        repository.append_event(
            answer.answer_id,
            AnswerAcceptedV2(
                answer_id=answer.answer_id,
                session_id=session.session_id,
                seq=1,
                scope_revision=1,
                inference_revision=1,
                binding_id=None,
                scope_id=None,
                data={},
            ),
        )
    )
    asyncio.run(
        repository.append_event(
            answer.answer_id,
            AnswerRefusedV2(
                answer_id=answer.answer_id,
                session_id=session.session_id,
                seq=2,
                scope_revision=1,
                inference_revision=1,
                binding_id=None,
                scope_id=None,
                data=AnswerRefusedData(reason="no_evidence"),
            ),
        )
    )
    replay = api.get(f"/v1/answers/{answer.answer_id}/events")
    assert replay.status_code == 200, replay.text
    assert [item["event"] for item in replay.json()] == [
        "answer.accepted",
        "answer.refused",
    ]
    streamed = api.get(
        f"/v1/answers/{answer.answer_id}/events",
        headers={"Accept": "text/event-stream", "Last-Event-ID": "1"},
    )
    assert streamed.status_code == 200
    assert "text/event-stream" in streamed.headers["content-type"]
    assert "id: 2" in streamed.text
    assert "event: answer.refused" in streamed.text
    assert "answer.accepted" not in streamed.text


def test_cli_upload_directory_completes_import(api: TestClient, tmp_path: Path) -> None:
    """The CLI uploads a real directory; the server job then builds the version."""
    import asyncio

    from qa_client import Client
    from qa_client.files import upload_directory
    from qa_service.worker import run_once

    kb = _create_kb(api)
    api.post(
        f"/v1/kbs/{kb['kb_id']}/sources",
        json={
            "source_id": "src_cli", "kb_id": kb["kb_id"], "kind": "upload",
            "display_name": "CLI 上传", "revision": "r1",
        },
    )
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "guide.md").write_text("# 指南\n\n先安装再配置。\n", encoding="utf-8")
    with Client("http://testserver", transport=_asgi_transport(api)) as client:
        result = upload_directory(
            client, corpus, source_id="src_cli", kb_id=str(kb["kb_id"])
        )
    assert result["added"] == ["guide.md"]
    assert result["job_id"]

    assert asyncio.run(run_once(api.app.state.container)) == result["job_id"]
    job = api.get(f"/v1/jobs/{result['job_id']}").json()
    assert job["state"] == "succeeded", job


def _asgi_transport(client: TestClient):  # type: ignore[no-untyped-def]
    """Synchronous bridge so the sync SDK exercises the real ASGI app."""
    import asyncio

    import httpx

    inner = httpx.ASGITransport(app=client.app)  # type: ignore[attr-defined]

    class _SyncTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            async def call() -> httpx.Response:
                return await inner.handle_async_request(request)

            response = asyncio.run(call())
            # The sync client requires a sync byte stream: buffer the body.
            asyncio.run(response.aread())
            return httpx.Response(
                response.status_code,
                headers=response.headers,
                content=response.content,
                request=request,
            )

        def close(self) -> None:
            asyncio.run(inner.aclose())

    return _SyncTransport()


def test_documents_and_qa_pairs_enter_a_rebuilt_snapshot(api: TestClient) -> None:
    """Directly entered content must reach a snapshot, not only file imports."""
    kb = _create_kb(api)
    document = _document(api, kb["kb_id"], "手册", "安装前请先备份配置。")
    qa = api.post(
        f"/v1/kbs/{kb['kb_id']}/qa-pairs",
        json={"kb_id": kb["kb_id"], "question": "怎么备份？", "answer": "复制配置文件。"},
    )
    assert qa.status_code == 202, qa.text
    qa_version = qa.json()["version_id"]
    assert qa_version, "content changes must produce a ready snapshot"
    assert qa.json()["job_id"] is None, "the rebuild is synchronous, not a job"

    versions = api.get(f"/v1/kbs/{kb['kb_id']}/versions").json()
    latest = [item for item in versions if item["version_id"] == qa_version][0]
    # §3.2.1: an ordinary content edit builds and *publishes*; only an explicit
    # ``stage=true`` would leave the new version READY-but-inactive.
    assert latest["state"] == "published"
    assert set(latest["document_revisions"]) == {
        document["document_id"],
        qa.json()["document_id"],
    }
    assert api.get(f"/v1/kbs/{kb['kb_id']}").json()["active_version_id"] == qa_version
    assert qa.json()["requires_publish"] is False

    chunks = _snapshot_chunks(api, kb["kb_id"], qa_version)
    texts = [chunk["text"] for chunk in chunks]
    assert any("备份" in text for text in texts)
    assert any(text.startswith("Question: 怎么备份？") for text in texts)

    # A later edit rebuilds from the whole base and keeps both content kinds.
    edited = api.patch(
        f"/v1/documents/{document['document_id']}",
        json={
            "kb_id": kb["kb_id"], "title": "手册", "text": "安装前请先备份配置与服务清单。",
            "expected_revision_id": api.get(
                f"/v1/documents/{document['document_id']}"
            ).json()["document"]["latest_revision_id"],
        },
    )
    assert edited.status_code == 200, edited.text
    next_version = edited.json()["version_id"]
    assert next_version and next_version != qa_version
    next_texts = [chunk["text"] for chunk in _snapshot_chunks(api, kb["kb_id"], next_version)]
    assert any("服务清单" in text for text in next_texts)
    assert any(text.startswith("Question: 怎么备份？") for text in next_texts)


def test_deleting_the_only_qa_publishes_an_empty_snapshot(api: TestClient) -> None:
    kb = _create_kb(api)
    qa = api.post(
        f"/v1/kbs/{kb['kb_id']}/qa-pairs",
        json={"kb_id": kb["kb_id"], "question": "only question", "answer": "only answer"},
    )
    assert qa.status_code == 202, qa.text
    initial = qa.json()["version_id"]
    # The edit already published ``initial``; this is a no-op CAS replay.
    assert api.post(
        f"/v1/versions/{initial}/publish", json={"expected_active_version_id": initial}
    ).status_code == 200
    pair = api.get(f"/v1/qa-pairs/{qa.json()['document_id']}").json()
    deleted = api.delete(
        f"/v1/qa-pairs/{pair['qa_id']}",
        params={"expected_revision_id": pair["revision_id"]},
    )
    assert deleted.status_code == 200, deleted.text
    empty_version = deleted.json()["version_id"]
    assert empty_version and empty_version != initial
    snapshot = api.get(f"/v1/versions/{empty_version}").json()
    # The empty snapshot was published by the same delete that built it.
    assert snapshot["state"] == "published"
    assert snapshot["document_revisions"] == {}
    assert _snapshot_chunks(api, kb["kb_id"], empty_version) == []
    assert api.get(f"/v1/kbs/{kb['kb_id']}").json()["active_version_id"] == empty_version


def test_deleting_the_only_document_publishes_an_empty_snapshot(api: TestClient) -> None:
    kb = _create_kb(api)
    receipt = _document(api, kb["kb_id"], "single", "only document")
    initial = receipt["version_id"]
    # Already active from the create; replaying the same CAS is a no-op.
    assert api.post(
        f"/v1/versions/{initial}/publish", json={"expected_active_version_id": initial}
    ).status_code == 200
    document_id = receipt["document_id"]
    latest = api.get(f"/v1/documents/{document_id}").json()
    deleted = api.delete(
        f"/v1/documents/{document_id}",
        params={"expected_revision_id": latest["revision"]["revision_id"]},
    )
    assert deleted.status_code == 200, deleted.text
    version = deleted.json()["version_id"]
    assert version and version != initial
    assert api.get(f"/v1/versions/{version}").json()["document_revisions"] == {}
    assert _snapshot_chunks(api, kb["kb_id"], version) == []
    assert api.get(f"/v1/kbs/{kb['kb_id']}").json()["active_version_id"] == version


def test_deleted_qa_pair_leaves_the_next_snapshot(api: TestClient) -> None:
    kb = _create_kb(api)
    _document(api, kb["kb_id"], "保留文档", "这段正文应当留在快照里。")
    qa = api.post(
        f"/v1/kbs/{kb['kb_id']}/qa-pairs",
        json={"kb_id": kb["kb_id"], "question": "旧问题", "answer": "旧答案"},
    ).json()
    pair = api.get(f"/v1/qa-pairs/{qa['document_id']}").json()
    deleted = api.delete(
        f"/v1/qa-pairs/{pair['qa_id']}?expected_revision_id={pair['revision_id']}"
    )
    assert deleted.status_code == 200, deleted.text
    version = deleted.json()["version_id"]
    assert version, "the remaining document must still rebuild a snapshot"
    texts = [chunk["text"] for chunk in _snapshot_chunks(api, kb["kb_id"], version)]
    assert not any("旧问题" in text for text in texts)
    assert any("这段正文" in text for text in texts)


def _snapshot_chunks(api: TestClient, kb_id: str, version_id: str) -> list[dict]:
    import asyncio

    files = api.app.state.container.snapshot_files
    chunks = asyncio.run(files.load_all_chunks(kb_id, version_id))
    return [chunk.model_dump() for chunk in chunks]


def test_kb_delete_is_refused_while_content_exists(api: TestClient) -> None:
    kb = _create_kb(api, name="有内容")
    api.post(
        f"/v1/kbs/{kb['kb_id']}/sources",
        json={
            "source_id": "src_del_api", "kb_id": kb["kb_id"], "kind": "upload",
            "display_name": "d", "revision": "r1",
        },
    )
    refused = api.delete(f"/v1/kbs/{kb['kb_id']}")
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "CONFLICT"
    assert api.get(f"/v1/kbs/{kb['kb_id']}").status_code == 200

    api.delete("/v1/sources/src_del_api")
    deleted = api.delete(f"/v1/kbs/{kb['kb_id']}")
    assert deleted.status_code == 202, deleted.text
    assert api.get(f"/v1/kbs/{kb['kb_id']}").status_code == 404


def test_widget_ticket_is_bounded_by_server_scope(api: TestClient) -> None:
    """A ticket carries only what the server already authorized, and expires."""
    from datetime import UTC, datetime

    kb = _create_kb(api)
    response = api.post("/v1/widget/tickets")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["ticket"].startswith("widget_")
    assert kb["kb_id"] in body["kb_ids"]
    assert body["session_id"] is None
    expires = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00"))
    assert expires > datetime.now(UTC)
    assert (expires - datetime.now(UTC)).total_seconds() <= 16 * 60


def _seed_answer(api: TestClient, *, suffix: str = "") -> tuple[str, str]:
    """Create a session + accepted answer directly, for feedback tests."""
    import asyncio

    from qa_contracts.answers import Session, SubmitAnswer
    from qa_contracts.models import EffectiveInference, InferencePolicy, InferenceSelection
    from qa_contracts.selection import AutoSelection, HistoryPolicy

    container = api.app.state.container
    assert api.get("/v1/kbs").status_code == 200
    repository = container.conversations
    session = asyncio.run(
        repository.create_session(
            Session(
                session_id=f"feedback-session{suffix}",
                principal_id="local-operator",
                selection=AutoSelection(),
                scope_revision=1,
                history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
                inference=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                inference_revision=1,
            )
        )
    )
    answer = asyncio.run(
        repository.accept_answer(
            session.session_id,
            SubmitAnswer(question=f"未解决问题{suffix}"),
            AutoSelection(),
            1,
            EffectiveInference(
                selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                profile_revision="profile-r1",
                source="request",
            ),
            1,
            "",
            "",
        )
    )
    return session.session_id, answer.answer_id


def test_feedback_idempotency_key_replays_and_rejects_a_different_body(api: TestClient) -> None:
    _session, answer_id = _seed_answer(api, suffix="-idem")
    body = {"rating": "dislike", "comment": "缺依据", "idempotency_key": "fb-key"}
    first = api.post(f"/v1/answers/{answer_id}/feedback", json=body)
    assert first.status_code == 201, first.text
    replay = api.post(f"/v1/answers/{answer_id}/feedback", json=body)
    assert replay.status_code == 201, replay.text
    assert replay.json()["feedback_id"] == first.json()["feedback_id"]
    issues = api.get("/v1/issues").json()
    assert len(issues) == 1

    changed = api.post(
        f"/v1/answers/{answer_id}/feedback",
        json={"rating": "like", "comment": "改主意", "idempotency_key": "fb-key"},
    )
    assert changed.status_code == 409, changed.text
    assert changed.json()["error"]["code"] == "CONFLICT"


def test_dislike_issue_records_its_source_feedback(api: TestClient) -> None:
    _session, answer_id = _seed_answer(api, suffix="-source")
    feedback = api.post(
        f"/v1/answers/{answer_id}/feedback",
        json={"rating": "dislike", "comment": "不对"},
    ).json()
    issue = api.get("/v1/issues").json()[0]
    assert issue["feedback_id"] == feedback["feedback_id"]
    assert issue["source"] == "user_dislike"
    assert issue["answer_id"] == answer_id


def test_feedback_validation_and_not_found_edges(api: TestClient) -> None:
    """Malformed requests are typed 4xx; unknown feedback targets are 404."""
    missing = api.post("/v1/answers/answer_missing/feedback", json={"rating": "like"})
    assert missing.status_code == 404, missing.text
    unknown_issue = api.get("/v1/issues/issue_missing")
    assert unknown_issue.status_code == 404, unknown_issue.text
    _session, answer_id = _seed_answer(api, suffix="-edges")
    liked = api.post(f"/v1/answers/{answer_id}/feedback", json={"rating": "like"})
    assert liked.status_code == 201, liked.text
    assert liked.json()["source"] == "user_dislike"
    # A like never opens an issue.
    assert api.get("/v1/issues").json() == []
    bad_status = api.get("/v1/issues", params={"status": "closed"})
    assert bad_status.status_code == 422, bad_status.text
    assert bad_status.json()["error"]["code"] == "VALIDATION_FAILED"


def test_refused_answer_feedback_is_sourced_as_a_refusal(api: TestClient) -> None:
    from qa_contracts.answers import AnswerTerminal

    _session, answer_id = _seed_answer(api, suffix="-refused")
    repository = api.app.state.container.conversations

    import asyncio

    async def refuse() -> None:
        answer = await repository.get_answer(answer_id)
        await repository.finalize_answer(
            answer_id,
            answer.model_copy(
                update={
                    "status": AnswerTerminal.REFUSED,
                    "refusal_reason": "no_evidence",
                }
            ),
            AnswerTerminal.PENDING.value,
        )

    asyncio.run(refuse())
    feedback = api.post(
        f"/v1/answers/{answer_id}/feedback",
        json={"rating": "dislike", "comment": "拒答"},
    )
    assert feedback.status_code == 201, feedback.text
    assert feedback.json()["source"] == "refused_answer"
    issue = api.get("/v1/issues").json()[0]
    assert issue["source"] == "refused_answer"
    assert issue["answer_id"] == answer_id


def test_linked_revision_requires_both_ids_and_a_published_version(api: TestClient) -> None:
    _session, answer_id = _seed_answer(api, suffix="-link-pair")
    api.post(f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"})
    issue_id = api.get("/v1/issues").json()[0]["issue_id"]
    only_version = api.patch(
        f"/v1/issues/{issue_id}",
        json={"status": "resolved", "linked_version_id": "ver_unknown"},
    )
    assert only_version.status_code == 422, only_version.text
    both_unknown = api.patch(
        f"/v1/issues/{issue_id}",
        json={
            "status": "resolved",
            "linked_version_id": "ver_unknown",
            "linked_revision_id": "rev_unknown",
        },
    )
    # The synthetic answer has no resolved scope/KB, so no cross-KB link is
    # allowed; either way a claim about an unknown version must not succeed.
    assert both_unknown.status_code in {403, 404, 409, 422}, both_unknown.text
    assert api.get(f"/v1/issues/{issue_id}").json()["revision"] == 0


def test_issue_resolution_requires_the_current_revision(api: TestClient) -> None:
    _session, answer_id = _seed_answer(api, suffix="-cas")
    api.post(f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"})
    issue = api.get("/v1/issues").json()[0]
    stale = api.patch(
        f"/v1/issues/{issue['issue_id']}",
        json={"status": "resolved", "note": "x", "expected_revision": 99},
    )
    assert stale.status_code == 409, stale.text
    ok = api.patch(
        f"/v1/issues/{issue['issue_id']}",
        json={"status": "resolved", "expected_revision": 0, "note": "补库后复核"},
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["revision"] == 1
    assert body["resolved_by"] == "local-operator"
    assert body["resolved_at"]
    assert body["resolution_note"] == "补库后复核"
    # The frozen lifecycle forbids resolving twice.
    again = api.patch(
        f"/v1/issues/{issue['issue_id']}",
        json={"status": "resolved", "expected_revision": 1},
    )
    assert again.status_code == 422, again.text


def test_issue_list_applies_limit_and_cursor(api: TestClient) -> None:
    for index in range(3):
        _session, answer_id = _seed_answer(api, suffix=f"-page{index}")
        api.post(f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"})
    page = api.get("/v1/issues", params={"limit": 2}).json()
    assert len(page) == 2
    rest = api.get("/v1/issues", params={"limit": 2, "cursor": page[-1]["issue_id"]}).json()
    assert rest and all(item["issue_id"] > page[-1]["issue_id"] for item in rest)


def test_feedback_supplement_retest_resolve_chain_is_durable(api: TestClient) -> None:
    """dislike → 补库发布 → 复测 → resolve 链接新版本；旧 citation 不被改写。"""
    import asyncio

    from qa_contracts.answers import Session, SubmitAnswer
    from qa_contracts.models import EffectiveInference, InferencePolicy, InferenceSelection
    from qa_contracts.selection import ExplicitSelection, HistoryPolicy, KBTarget

    container = api.app.state.container
    kb = _create_kb(api)
    _document(api, kb["kb_id"], "安装", "安装步骤：运行安装程序。")
    versions = api.get(f"/v1/kbs/{kb['kb_id']}/versions").json()
    first_version = versions[-1]["version_id"]
    # The create already published it; replay the same CAS (a no-op).
    api.post(
        f"/v1/versions/{first_version}/publish",
        json={"expected_active_version_id": first_version},
    )
    first_snapshot = api.get(f"/v1/versions/{first_version}").json()
    selected = ExplicitSelection(targets=[KBTarget(kb_id=kb["kb_id"], version_id=first_version)])

    repository = container.conversations
    session = asyncio.run(
        repository.create_session(
            Session(
                session_id="chain-session",
                principal_id="local-operator",
                selection=selected,
                scope_revision=1,
                history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
                inference=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                inference_revision=1,
            )
        )
    )
    answer = asyncio.run(
        repository.accept_answer(
            session.session_id,
            SubmitAnswer(question="安装步骤"),
            selected,
            1,
            EffectiveInference(
                selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                profile_revision="profile-r1",
                source="request",
            ),
            1,
            "",
            "",
        )
    )
    feedback = api.post(
        f"/v1/answers/{answer.answer_id}/feedback",
        json={"rating": "dislike", "comment": "缺少回滚步骤", "idempotency_key": "chain"},
    )
    assert feedback.status_code == 201, feedback.text
    assert feedback.json()["question"] == "安装步骤"
    issue = api.get("/v1/issues").json()[0]

    # Operator supplements the KB; §3.2.1 publishes the new version directly.
    _document(api, kb["kb_id"], "安装与回滚", "回滚步骤：先停止服务。")
    versions = api.get(f"/v1/kbs/{kb['kb_id']}/versions").json()
    second_version = versions[-1]["version_id"]
    assert second_version != first_version
    second_snapshot = api.get(f"/v1/versions/{second_version}").json()
    assert second_snapshot["state"] == "published"
    assert api.get(f"/v1/kbs/{kb['kb_id']}").json()["active_version_id"] == second_version
    new_revisions = {
        revision
        for document_id, revision in second_snapshot["document_revisions"].items()
        if document_id not in first_snapshot["document_revisions"]
    }
    assert new_revisions
    linked_revision = new_revisions.pop()

    # A resolution may not invent a revision that is not in the linked version.
    bogus = api.patch(
        f"/v1/issues/{issue['issue_id']}",
        json={
            "status": "resolved",
            "expected_revision": 0,
            "linked_version_id": second_version,
            "linked_revision_id": "rev_not_in_snapshot",
        },
    )
    assert bogus.status_code == 422, bogus.text

    resolved = api.patch(
        f"/v1/issues/{issue['issue_id']}",
        json={
            "status": "resolved",
            "expected_revision": 0,
            "note": "已补回滚步骤",
            "linked_version_id": second_version,
            "linked_revision_id": linked_revision,
        },
    )
    assert resolved.status_code == 200, resolved.text
    body = resolved.json()
    assert body["linked_version_id"] == second_version
    assert body["linked_revision_id"] == linked_revision
    assert body["resolution_note"] == "已补回滚步骤"
    assert body["status"] == "resolved"

    # The old published version and its revision must stay readable/unchanged.
    unchanged = api.get(f"/v1/versions/{first_version}").json()
    assert unchanged["document_revisions"] == first_snapshot["document_revisions"]
    # The revision the user originally saw keeps its immutable text, so the
    # feedback's provenance is not rewritten by the supplement.
    old_revision_id = next(iter(first_snapshot["document_revisions"].values()))
    old_document = api.get(f"/v1/documents/{next(iter(first_snapshot['document_revisions']))}")
    assert old_document.status_code == 200, old_document.text
    assert old_document.json()["revision"]["revision_id"] == old_revision_id
    assert linked_revision != old_revision_id
    assert api.get(f"/v1/kbs/{kb['kb_id']}").json()["active_version_id"] == second_version


def test_feedback_and_issue_permissions_are_fail_closed(api: TestClient) -> None:
    """A non-owner cannot submit feedback; a non-admin cannot resolve."""
    from qa_contracts.models import AccessScope
    from qa_contracts.operations import Principal
    from qa_service.deps import get_principal, scaffold_scope

    _session, answer_id = _seed_answer(api, suffix="-perm")
    app = api.app

    def viewer() -> Principal:
        return Principal(principal_id="viewer", is_admin=False)

    app.dependency_overrides[get_principal] = viewer
    try:
        denied = api.post(
            f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"}
        )
    finally:
        app.dependency_overrides.clear()
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "PERMISSION_DENIED"

    # Dislike as the owner creates an issue, then a viewer may not resolve it.
    api.post(f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"})
    issue = api.get("/v1/issues").json()[0]
    app.dependency_overrides[get_principal] = viewer
    app.dependency_overrides[scaffold_scope] = lambda: AccessScope(
        principal_id="viewer", can_manage_kb=False
    )
    try:
        denied_resolve = api.patch(
            f"/v1/issues/{issue['issue_id']}", json={"status": "resolved"}
        )
        denied_retest = api.post(f"/v1/issues/{issue['issue_id']}/retest", json={})
    finally:
        app.dependency_overrides.clear()
    assert denied_resolve.status_code == 403, denied_resolve.text
    assert denied_retest.status_code == 403, denied_retest.text


def test_repeated_dislikes_on_one_answer_share_a_single_issue(api: TestClient) -> None:
    _session, answer_id = _seed_answer(api, suffix="-repeat")
    for index in range(3):
        response = api.post(
            f"/v1/answers/{answer_id}/feedback",
            json={"rating": "dislike", "comment": f"第{index}次"},
        )
        assert response.status_code == 201, response.text
    issues = api.get("/v1/issues").json()
    assert len(issues) == 1
    assert issues[0]["feedback_id"] is not None


def test_concurrent_issue_resolutions_only_one_wins(api: TestClient) -> None:
    """Two writers presenting the same revision: exactly one CAS succeeds."""
    import asyncio

    _session, answer_id = _seed_answer(api, suffix="-race")
    api.post(f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"})
    issue = api.get("/v1/issues").json()[0]
    repository = api.app.state.container.feedback

    from qa_contracts.errors import Conflict
    from qa_contracts.operations import IssueStatus

    async def attempt() -> str:
        current = await repository.get_issue(issue["issue_id"])
        try:
            await repository.update_issue(
                current.model_copy(update={"status": IssueStatus.RESOLVED}),
                current.revision,
            )
            return "won"
        except Conflict:
            # Only a lost CAS may be swallowed; any other error is a real bug.
            return "lost"

    async def race() -> list[str]:
        return list(await asyncio.gather(attempt(), attempt()))

    results = asyncio.run(race())
    assert sorted(results) == ["lost", "won"]
    assert api.get(f"/v1/issues/{issue['issue_id']}").json()["revision"] == 1


def test_issue_reads_are_operator_only(api: TestClient) -> None:
    from qa_contracts.operations import Principal
    from qa_service.deps import get_principal

    _session, answer_id = _seed_answer(api, suffix="-read-guard")
    api.post(f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"})
    issue = api.get("/v1/issues").json()[0]
    api.app.dependency_overrides[get_principal] = lambda: Principal(principal_id="viewer")
    try:
        listed = api.get("/v1/issues")
        detail = api.get(f"/v1/issues/{issue['issue_id']}")
    finally:
        api.app.dependency_overrides.clear()
    assert listed.status_code == 403, listed.text
    assert detail.status_code == 403, detail.text


def test_issue_resolution_rejects_cross_kb_and_unpublished_links(api: TestClient) -> None:
    import asyncio

    from qa_contracts.answers import Session, SubmitAnswer
    from qa_contracts.models import EffectiveInference, InferenceSelection
    from qa_contracts.selection import ExplicitSelection, HistoryPolicy, KBTarget

    original = _create_kb(api, "original")
    other = _create_kb(api, "other")
    original_doc = _document(api, original["kb_id"], "original", "Original knowledge base text")
    # Explicit staging keeps the other base's version READY (never published),
    # which is exactly the link this test must reject.
    other_doc = _document(
        api, other["kb_id"], "other", "Other knowledge base text", stage=True
    )
    original_version = api.get(f"/v1/kbs/{original['kb_id']}/versions").json()[-1]
    other_version = api.get(f"/v1/kbs/{other['kb_id']}/versions").json()[-1]
    assert other_version["state"] == "ready"
    assert api.post(
        f"/v1/versions/{original_version['version_id']}/publish",
        json={"expected_active_version_id": original_version["version_id"]},
    ).status_code == 200
    selected = ExplicitSelection(targets=[KBTarget(
        kb_id=original["kb_id"], version_id=original_version["version_id"]
    )])
    repository = api.app.state.container.conversations

    async def seed() -> str:
        session = await repository.create_session(Session(
            session_id="origin-link-session", principal_id="local-operator",
            selection=selected, scope_revision=1,
            history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
            inference=InferenceSelection(), inference_revision=1,
        ))
        answer = await repository.accept_answer(
            session.session_id, SubmitAnswer(question="original question"), selected, 1,
            EffectiveInference(selection=InferenceSelection(), source="request"),
            1, "", "",
        )
        return answer.answer_id

    answer_id = asyncio.run(seed())
    assert original_doc["document_id"] in original_version["document_revisions"]
    assert other_doc["document_id"] in other_version["document_revisions"]
    api.post(f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"})
    issue_id = api.get("/v1/issues").json()[0]["issue_id"]
    other_revision = next(iter(other_version["document_revisions"].values()))
    body = {
        "status": "resolved", "expected_revision": 0, "note": "cross KB",
        "linked_version_id": other_version["version_id"],
        "linked_revision_id": other_revision,
    }
    unpublished = api.patch(f"/v1/issues/{issue_id}", json=body)
    assert unpublished.status_code in {409, 422}, unpublished.text
    assert api.post(
        f"/v1/versions/{other_version['version_id']}/publish",
        json={"expected_active_version_id": None},
    ).status_code == 200
    cross_kb = api.patch(f"/v1/issues/{issue_id}", json=body)
    assert cross_kb.status_code in {403, 422}, cross_kb.text
    assert api.get(f"/v1/issues/{issue_id}").json()["revision"] == 0


def test_feedback_submit_is_atomic_when_issue_insert_fails(api: TestClient, monkeypatch) -> None:
    import asyncio

    _session, answer_id = _seed_answer(api, suffix="-atomic")
    repository = api.app.state.container.feedback
    original = repository.create_issue

    async def fail(_issue):
        raise RuntimeError("issue insert failure")

    monkeypatch.setattr(repository, "create_issue", fail)
    response = api.post(
        f"/v1/answers/{answer_id}/feedback",
        json={"rating": "dislike", "idempotency_key": "atomic"},
    )
    # The request-scoped service shares this container repository.
    assert response.status_code == 500, response.text
    assert asyncio.run(repository.find_feedback("local-operator", answer_id, "atomic")) is None
    monkeypatch.setattr(repository, "create_issue", original)
    retried = api.post(
        f"/v1/answers/{answer_id}/feedback",
        json={"rating": "dislike", "idempotency_key": "atomic"},
    )
    assert retried.status_code == 201, retried.text
    assert len(api.get("/v1/issues").json()) == 1


def test_resolution_cannot_rewrite_the_recorded_retest(api: TestClient) -> None:
    import asyncio

    from qa_contracts.operations import IssueStatus

    _session, answer_id = _seed_answer(api, suffix="-retest-audit")
    api.post(f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"})
    issue_id = api.get("/v1/issues").json()[0]["issue_id"]
    repository = api.app.state.container.feedback

    async def record_retest() -> None:
        issue = await repository.get_issue(issue_id)
        await repository.update_issue(
            issue.model_copy(update={"retest_answer_id": "answer_recorded_retest"}),
            issue.revision,
        )

    asyncio.run(record_retest())
    foreign = api.patch(
        f"/v1/issues/{issue_id}",
        json={"status": "resolved", "retest_answer_id": "answer_invented"},
    )
    assert foreign.status_code == 422, foreign.text
    assert api.get(f"/v1/issues/{issue_id}").json()["revision"] == 1

    resolved = api.patch(
        f"/v1/issues/{issue_id}",
        json={
            "status": "resolved",
            "expected_revision": 1,
            # A recorded-but-missing retest is audit, not proof; the operator
            # must state why the issue is considered resolved.
            "note": "复测记录保留；人工复核补库文本",
        },
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["retest_answer_id"] == "answer_recorded_retest"
    assert resolved.json()["status"] == IssueStatus.RESOLVED.value


def test_retest_conflicts_when_issue_changes_during_answer(api: TestClient, monkeypatch) -> None:
    from qa_contracts.answers import Answer
    from qa_service.conversations import ConversationService

    _session, answer_id = _seed_answer(api, suffix="-retest-race")
    api.post(f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"})
    issue = api.get("/v1/issues").json()[0]
    repository = api.app.state.container.feedback

    async def concurrent_edit(self, session_id, request, principal, access):
        current = await repository.get_issue(issue["issue_id"])
        await repository.update_issue(
            current.model_copy(update={"resolution_note": "another operator updated this"}),
            current.revision,
        )
        return Answer(answer_id="answer_retest", session_id=session_id, question=request.question)

    async def cancelled(self, answer_id, principal):
        assert answer_id == "answer_retest"
        return None

    monkeypatch.setattr(ConversationService, "accept", concurrent_edit)
    monkeypatch.setattr(ConversationService, "cancel", cancelled)
    response = api.post(f"/v1/issues/{issue['issue_id']}/retest", json={
        "expected_issue_revision": issue["revision"],
    })
    assert response.status_code == 409, response.text
    current = api.get(f"/v1/issues/{issue['issue_id']}").json()
    assert current["revision"] == 1
    assert current["retest_answer_id"] is None
    assert current["resolution_note"] == "another operator updated this"
