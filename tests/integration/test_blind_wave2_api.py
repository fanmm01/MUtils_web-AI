"""1-to-1 regression suite for Wave 2 Worker C (ServiceAPI + scripts/run.py).

Covers all 13 assigned blind-review items:
- B-P0-02: verify_model authz before enqueue/idempotency + inline lease claim vs worker race
- B-P0-03: idempotent replay re-checks revoked KB access (ask, answers, retest)
- B-P0-04: require_kb_read vs require_kb_manage + ScopeDep on jobs/sources/kbs/profiles
- B-P1-37: synchronous 403 for unauthorized inference policy/profile across search/preview/accept
- B-P1-38: atomic concurrent POST /v1/ask (session_id=None) with Idempotency-Key
- B-P1-39: confirm_install retry after failed/cancelled job allocates fresh job_id
- B-P1-40: slash-containing Ollama model_id on GET /v1/models/{id} and POST .../verifications
- B-P1-41: GET /v1/issues, X-Issue-Stats, GET/PATCH /v1/issues/{id} enforce KB scope
- B-P1-42: import preview/apply and version-diff authorize before scanning or diffing
- B-P1-43: answer events rejects negative Last-Event-ID and paginates JSON replay beyond 200
- B-P2-25: reader CSP header, balanced Markdown link stack, _MAX_RENDER_CHARS, OpenAPI contract
- B-P2-26: stale worker exits silently after lease preemption + async lifespan closes SQLiteStore
- B-P2-28: run.py chunk_overlap=0, cold-start model capabilities, --reload factory, compat 501
"""

from __future__ import annotations

import argparse
import asyncio
import json
import threading
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from qa_contracts.answers import (
    AnswerEvent,
    AnswerTerminal,
    CitationReadingContext,
)
from qa_contracts.errors import Conflict, ProviderUnavailable
from qa_contracts.models import (
    AccessScope,
    InferencePolicy,
)
from qa_contracts.operations import Job, JobCommand, JobKind, JobState
from qa_infrastructure.sqlite import SQLiteStore
from qa_service import document_view, worker
from qa_service.app import create_app
from qa_service.deps import scaffold_scope
from qa_service.models import build_model_runtime
from qa_service.settings import ChunkingSettings, ExternalProviderSettings, Settings

_DIGEST_A = "sha256:" + "a" * 64


class FakeTransport:
    def __init__(self) -> None:
        self.get_responses: dict[str, Mapping[str, Any]] = {}
        self.post_responses: dict[str, Mapping[str, Any]] = {}
        self.stream_responses: dict[str, list[Mapping[str, Any]]] = {}
        self.embed_calls = 0
        self.stream_calls = 0
        self.embed_gate_started: asyncio.Event | None = None
        self.embed_gate_release: asyncio.Event | None = None

    async def get(self, url: str) -> Mapping[str, Any]:
        if url not in self.get_responses:
            raise ProviderUnavailable(f"unrecorded GET {url}")
        return self.get_responses[url]

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        if url.endswith("/api/embed"):
            self.embed_calls += 1
            if self.embed_gate_started is not None:
                self.embed_gate_started.set()
            if self.embed_gate_release is not None:
                await self.embed_gate_release.wait()
            return self.post_responses.get(url, {"embeddings": [[1.0]]})
        if url in self.post_responses:
            return self.post_responses[url]
        raise ProviderUnavailable(f"unrecorded POST {url}")

    async def _stream(self, url: str, body: Mapping[str, Any]) -> AsyncIterator[Mapping[str, Any]]:
        self.stream_calls += 1
        if url not in self.stream_responses:
            raise ProviderUnavailable(f"unrecorded STREAM {url}")
        for item in self.stream_responses[url]:
            yield item

    def stream_json(self, url: str, body: Mapping[str, Any]) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


def _make_settings(
    tmp_path: Path,
    *,
    organized_answers: bool = False,
    external_providers: list[ExternalProviderSettings] | None = None,
    source_roots: dict[str, Path] | None = None,
) -> Settings:
    return Settings(
        mode="operational",
        organized_answers=organized_answers,
        data_dir=tmp_path / "var",
        runtime_targets=[
            {"target_id": "ollama-local", "kind": "ollama", "display_name": "local"}
        ],
        runtime_endpoints={"ollama-local": "http://127.0.0.1:11434"},
        external_providers=external_providers or [],
        source_roots=source_roots or {},
        chunking=ChunkingSettings(target_tokens=120, overlap_tokens=20),
    )


def _setup_app(
    tmp_path: Path,
    *,
    organized_answers: bool = False,
    external_providers: list[ExternalProviderSettings] | None = None,
    source_roots: dict[str, Path] | None = None,
):
    db = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(db).migrate("head"))
    settings = _make_settings(
        tmp_path,
        organized_answers=organized_answers,
        external_providers=external_providers,
        source_roots=source_roots,
    )
    app = create_app(settings)
    return app, settings


def _create_profile(
    client: TestClient,
    *,
    profile_id: str | None = None,
    policy: str = "local_only",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "roles": {
            role: {
                "model_id": "ollama-local:qwen3:8b",
                "exact_tag": "qwen3:8b",
                "digest": _DIGEST_A,
                "identity_status": "resolved",
                "runtime_target_id": "ollama-local",
            }
            for role in ("generator", "support_checker", "token_counter")
        },
        "policy_default": policy,
    }
    if profile_id is not None:
        body["profile_id"] = profile_id
    response = client.post("/v1/inference-profiles", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _wait_answer(client: TestClient, answer_id: str) -> dict[str, Any]:
    for _ in range(400):
        current = client.get(f"/v1/answers/{answer_id}").json()
        if current.get("status") != "pending":
            return current
        threading.Event().wait(0.02)
    raise AssertionError(f"answer {answer_id} stayed pending")


# ---------------------------------------------------------------------------
# 1. B-P0-02: verify_model authz before enqueue + inline lease claim vs worker
# ---------------------------------------------------------------------------


def test_b_p0_02_verify_model_authz_before_enqueue_and_replay(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("TEST_EXT_KEY", "secret-token")
    ext = ExternalProviderSettings(
        target_id="ext1",
        endpoint="https://example.test",
        api_key_env="TEST_EXT_KEY",
        stream=False,
    )
    app, _ = _setup_app(tmp_path, external_providers=[ext])
    transport = FakeTransport()
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A}]
    }

    def ext_provider(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "remote-chat"}]})
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "OK"}}]}
        )

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        runtime = build_model_runtime(app.state.container)
        assert runtime is not None
        runtime.swap_transport(transport)
        runtime.external_runtimes["ext1"]._transport = httpx.MockTransport(ext_provider)

        assert client.post("/v1/models/discovery", json={"target_ids": []}).status_code == 202
        models = client.get("/v1/models").json()["items"]
        local_model = next(
            m["model_id"] for m in models if m["runtime_target_id"] == "ollama-local"
        )
        ext_model = next(m["model_id"] for m in models if m["runtime_target_id"] == "ext1")

        # 1) Unprivileged caller (can_manage_models=False) must be rejected BEFORE
        #    idempotency/enqueue — replay must also fail with 403 and worker finds nothing.
        app.dependency_overrides[scaffold_scope] = lambda: AccessScope(
            principal_id="viewer",
            can_manage_models=False,
            allowed_policies=[InferencePolicy.LOCAL_ONLY, InferencePolicy.CONFIGURED],
        )
        try:
            first = client.post(
                f"/v1/models/{local_model}/verifications",
                json={"roles": ["embedder"]},
                headers={"Idempotency-Key": "unpriv-key"},
            )
            replay = client.post(
                f"/v1/models/{local_model}/verifications",
                json={"roles": ["embedder"]},
                headers={"Idempotency-Key": "unpriv-key"},
            )
        finally:
            app.dependency_overrides.clear()
        assert first.status_code == 403 and first.json()["error"]["code"] == "PERMISSION_DENIED"
        assert replay.status_code == 403 and replay.json()["error"]["code"] == "PERMISSION_DENIED"
        assert client.portal is not None
        assert (
            client.portal.call(
                app.state.container.jobs.find_by_idempotency, "model_verify", "unpriv-key"
            )
            is None
        )
        assert client.portal.call(worker.run_once, app.state.container) is None
        assert client.get(f"/v1/models/{local_model}").json()["verified_roles"] == []

        # 2) Manager without CONFIGURED policy cannot enqueue/verify an external model.
        app.dependency_overrides[scaffold_scope] = lambda: AccessScope(
            principal_id="local-only-admin",
            can_manage_models=True,
            allowed_policies=[InferencePolicy.LOCAL_ONLY],
        )
        try:
            ext_first = client.post(
                f"/v1/models/{ext_model}/verifications",
                json={"roles": ["generator"]},
                headers={"Idempotency-Key": "ext-denied-key"},
            )
            ext_replay = client.post(
                f"/v1/models/{ext_model}/verifications",
                json={"roles": ["generator"]},
                headers={"Idempotency-Key": "ext-denied-key"},
            )
        finally:
            app.dependency_overrides.clear()
        assert ext_first.status_code == 403
        assert ext_replay.status_code == 403
        assert (
            client.portal.call(
                app.state.container.jobs.find_by_idempotency, "model_verify", "ext-denied-key"
            )
            is None
        )
        assert client.portal.call(worker.run_once, app.state.container) is None
        assert client.get(f"/v1/models/{ext_model}").json()["verified_roles"] == []


@pytest.mark.asyncio
async def test_b_p0_02_verify_model_claims_lease_preventing_worker_race(tmp_path: Path) -> None:
    db = tmp_path / "var" / "qa.sqlite3"
    await SQLiteStore(db).migrate("head")
    app = create_app(_make_settings(tmp_path))
    transport = FakeTransport()
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A}]
    }
    started = asyncio.Event()
    release = asyncio.Event()
    transport.embed_gate_started = started
    transport.embed_gate_release = release

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.get("/v1/kbs")).status_code == 200
        runtime = build_model_runtime(app.state.container)
        assert runtime is not None
        runtime.swap_transport(transport)
        assert (
            await client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
        ).status_code == 202
        model_id = (await client.get("/v1/models")).json()["items"][0]["model_id"]

        verify_task = asyncio.create_task(
            client.post(
                f"/v1/models/{model_id}/verifications",
                json={"roles": ["embedder"]},
                headers={"Idempotency-Key": "race-verify-1"},
            )
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)

        # While HTTP verification is in flight, qa-worker must NOT steal the job!
        claimed_by_worker = await worker.run_once(app.state.container, worker_id="bg-worker")
        assert claimed_by_worker is None
        job = await app.state.container.jobs.find_by_idempotency("model_verify", "race-verify-1")
        assert job is not None
        assert job.state == JobState.RUNNING
        assert job.worker_id is not None

        release.set()
        resp = await verify_task
        assert resp.status_code == 202, resp.text
        assert resp.json()["state"] == "succeeded"
        assert resp.json()["worker_id"] is None
        assert transport.embed_calls == 1
    await app.state.container.store.close()


# ---------------------------------------------------------------------------
# 2. B-P0-03: Idempotent replay re-checks revoked KB access
# ---------------------------------------------------------------------------


def test_b_p0_03_revoked_kb_blocks_idempotent_replay_on_ask_answers_and_retest(
    tmp_path: Path,
) -> None:
    app, _ = _setup_app(tmp_path)
    transport = FakeTransport()
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        runtime = build_model_runtime(app.state.container)
        assert runtime is not None
        runtime.swap_transport(transport)
        client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})

        kb = client.post("/v1/kbs", json={"name": "机密库", "description": "机密"}).json()
        client.post(
            f"/v1/kbs/{kb['kb_id']}/documents",
            json={"kb_id": kb["kb_id"], "title": "机密", "text": "机密代号：OMEGA-99。"},
        )
        profile = _create_profile(client)
        chunk_id = client.post("/v1/search", json={"question": "机密代号"}).json()["hits"][0][
            "chunk_id"
        ]
        sentence = json.dumps({"text": "机密代号：OMEGA-99。", "citation_ids": [chunk_id]})
        transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
            {"response": sentence + "\n", "done": True}
        ]
        inference = {"profile_id": profile["profile_id"], "policy": "local_only"}

        ask_resp = client.post(
            "/v1/ask",
            json={"question": "机密代号", "inference": inference},
            headers={"Idempotency-Key": "replay-ask"},
        )
        assert ask_resp.status_code == 200, ask_resp.text
        ask_answer = ask_resp.json()["answer"]
        assert ask_answer["status"] == "completed"
        session_id = ask_answer["session_id"]

        sub_resp = client.post(
            f"/v1/sessions/{session_id}/answers",
            json={"question": "机密代号", "inference": inference},
            headers={"Idempotency-Key": "replay-submit"},
        )
        assert sub_resp.status_code == 202, sub_resp.text
        sub_answer = _wait_answer(client, sub_resp.json()["answer"]["answer_id"])
        assert sub_answer["status"] == "completed"

        assert (
            client.post(
                f"/v1/answers/{ask_answer['answer_id']}/feedback",
                json={"rating": "dislike"},
            ).status_code
            == 201
        )
        issue = client.get("/v1/issues").json()[0]
        retest_resp = client.post(
            f"/v1/issues/{issue['issue_id']}/retest",
            json={"inference": inference},
            headers={"Idempotency-Key": "replay-retest"},
        )
        assert retest_resp.status_code == 202, retest_resp.text
        retest_answer = _wait_answer(client, retest_resp.json()["answer"]["answer_id"])
        assert retest_answer["status"] == "completed"

        # Revoke kb_secret from the caller's scope.
        app.dependency_overrides[scaffold_scope] = lambda: AccessScope(
            principal_id="local-operator",
            kb_ids=[],
            can_manage_kb=True,
            can_manage_models=True,
            allowed_policies=[InferencePolicy.LOCAL_ONLY],
            allowed_profile_ids=[profile["profile_id"]],
        )
        try:
            assert client.get(f"/v1/answers/{ask_answer['answer_id']}").status_code == 403
            replay_ask = client.post(
                "/v1/ask",
                json={"question": "机密代号", "inference": inference},
                headers={"Idempotency-Key": "replay-ask"},
            )
            assert replay_ask.status_code == 403, replay_ask.text
            assert replay_ask.json()["error"]["code"] == "PERMISSION_DENIED"

            replay_sub = client.post(
                f"/v1/sessions/{session_id}/answers",
                json={"question": "机密代号", "inference": inference},
                headers={"Idempotency-Key": "replay-submit"},
            )
            assert replay_sub.status_code == 403, replay_sub.text
            assert replay_sub.json()["error"]["code"] == "PERMISSION_DENIED"

            replay_retest = client.post(
                f"/v1/issues/{issue['issue_id']}/retest",
                json={"inference": inference},
                headers={"Idempotency-Key": "replay-retest"},
            )
            assert replay_retest.status_code == 403, replay_retest.text
            assert replay_retest.json()["error"]["code"] == "PERMISSION_DENIED"
        finally:
            app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 3. B-P0-04: Read vs manage split & ScopeDep across jobs/sources/kbs/profiles
# ---------------------------------------------------------------------------


def test_b_p0_04_read_vs_manage_and_missing_scope_deps(tmp_path: Path) -> None:
    root_dir = tmp_path / "local_root"
    root_dir.mkdir()
    (root_dir / "note.md").write_text("# Note\n\nBody.\n", encoding="utf-8")

    app, _ = _setup_app(tmp_path, source_roots={"r1": root_dir})
    transport = FakeTransport()
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        runtime = build_model_runtime(app.state.container)
        assert runtime is not None
        runtime.swap_transport(transport)

        kb_a = client.post("/v1/kbs", json={"name": "KB-A"}).json()["kb_id"]
        kb_b = client.post("/v1/kbs", json={"name": "KB-B"}).json()["kb_id"]
        doc_a = client.post(
            f"/v1/kbs/{kb_a}/documents",
            json={"kb_id": kb_a, "title": "Doc A", "text": "Hello A"},
        ).json()["document_id"]
        qa_receipt = client.post(
            f"/v1/kbs/{kb_a}/qa-pairs",
            json={"kb_id": kb_a, "question": "Q?", "answer": "A."},
        )
        assert qa_receipt.status_code == 202, qa_receipt.text
        qa_a = client.get(f"/v1/kbs/{kb_a}/qa-pairs").json()["items"][0]["qa_id"]
        src_a = client.post(
            f"/v1/kbs/{kb_a}/sources",
            json={
                "kb_id": kb_a,
                "source_id": "src-a",
                "kind": "upload",
                "display_name": "Upload A",
                "revision": "r1",
            },
        ).json()["source_id"]
        ver_a = client.get(f"/v1/kbs/{kb_a}/versions").json()[-1]["version_id"]

        prof_allowed = _create_profile(client, profile_id="prof-allowed")["profile_id"]
        prof_secret = _create_profile(client, profile_id="prof-secret")["profile_id"]

        assert client.portal is not None
        jobs = app.state.container.jobs
        assert jobs is not None

        async def seed_jobs():
            j_a = await jobs.enqueue(
                JobCommand(kind=JobKind.IMPORT, payload={"kb_id": kb_a}), "job-imp-a"
            )
            j_b = await jobs.enqueue(
                JobCommand(kind=JobKind.IMPORT, payload={"kb_id": kb_b}), "job-imp-b"
            )
            j_inst = await jobs.enqueue(
                JobCommand(
                    kind=JobKind.MODEL_INSTALL,
                    payload={
                        "target_id": "ollama-local",
                        "model_ref": "bge-m3:latest",
                        "preview_id": "p1",
                        "handle_id": "h1",
                    },
                ),
                "job-inst-1",
            )
            j_ver = await jobs.enqueue(
                JobCommand(
                    kind=JobKind.MODEL_VERIFY,
                    payload={"model_id": "ollama-local:qwen3:8b", "roles": ["generator"]},
                ),
                "job-ver-1",
            )
            return j_a.job_id, j_b.job_id, j_inst.job_id, j_ver.job_id

        job_a, job_b, job_inst, job_ver = client.portal.call(seed_jobs)

        # Read-only viewer granted only kb_a and prof_allowed.
        app.dependency_overrides[scaffold_scope] = lambda: AccessScope(
            principal_id="viewer",
            kb_ids=[kb_a],
            can_manage_kb=False,
            can_manage_models=False,
            allowed_policies=[InferencePolicy.LOCAL_ONLY],
            allowed_profile_ids=[prof_allowed],
        )
        try:
            # Authorized reads succeed.
            assert client.get(f"/v1/kbs/{kb_a}").status_code == 200
            assert client.get(f"/v1/kbs/{kb_a}/documents").status_code == 200
            assert client.get(f"/v1/documents/{doc_a}").status_code == 200
            assert client.get(f"/v1/kbs/{kb_a}/qa-pairs").status_code == 200
            assert client.get(f"/v1/qa-pairs/{qa_a}").status_code == 200
            assert client.get(f"/v1/kbs/{kb_a}/sources").status_code == 200
            assert client.get(f"/v1/sources/{src_a}").status_code == 200
            assert client.get(f"/v1/kbs/{kb_a}/versions").status_code == 200
            assert client.get(f"/v1/versions/{ver_a}").status_code == 200
            assert client.get(f"/v1/jobs/{job_a}").status_code == 200
            assert client.get(f"/v1/jobs/{job_a}/events").status_code == 200
            assert client.get(f"/v1/inference-profiles/{prof_allowed}").status_code == 200

            # ALL management / write / cross-KB / model-job / unauthorized-profile routes -> 403!
            forbidden_requests = [
                ("POST", "/v1/kbs", {"name": "New"}),
                ("PATCH", f"/v1/kbs/{kb_a}", {"name": "Renamed"}),
                ("DELETE", f"/v1/kbs/{kb_a}", None),
                ("POST", f"/v1/kbs/{kb_a}/publish", {}),
                ("POST", f"/v1/kbs/{kb_a}/documents", {"kb_id": kb_a, "title": "X", "text": "x"}),
                ("PATCH", f"/v1/documents/{doc_a}", {"kb_id": kb_a, "title": "X", "text": "x"}),
                ("DELETE", f"/v1/documents/{doc_a}", None),
                (
                    "POST",
                    f"/v1/kbs/{kb_a}/qa-pairs",
                    {"kb_id": kb_a, "question": "q", "answer": "a"},
                ),
                ("PATCH", f"/v1/qa-pairs/{qa_a}", {"kb_id": kb_a, "question": "q", "answer": "a"}),
                ("DELETE", f"/v1/qa-pairs/{qa_a}", None),
                ("GET", "/v1/source-roots", None),
                ("POST", "/v1/source-roots/r1/scan", None),
                (
                    "POST",
                    f"/v1/kbs/{kb_a}/sources",
                    {
                        "kb_id": kb_a,
                        "source_id": "src-new",
                        "kind": "upload",
                        "display_name": "u",
                        "revision": "r1",
                    },
                ),
                (
                    "PATCH",
                    f"/v1/sources/{src_a}",
                    {
                        "kb_id": kb_a,
                        "source_id": src_a,
                        "kind": "upload",
                        "display_name": "u2",
                        "revision": "r2",
                    },
                ),
                ("DELETE", f"/v1/sources/{src_a}", None),
                ("POST", "/v1/uploads", {"source_id": src_a, "files": []}),
                ("POST", f"/v1/kbs/{kb_a}/imports/preview", {"kb_id": kb_a, "source_id": src_a}),
                (
                    "POST",
                    f"/v1/kbs/{kb_a}/imports",
                    {"kb_id": kb_a, "source_id": src_a, "expected_preview_hash": "h"},
                ),
                ("POST", f"/v1/sources/{src_a}/sync", {}),
                ("POST", f"/v1/versions/{ver_a}/publish", {}),
                ("POST", f"/v1/kbs/{kb_a}/rollback", {"target_version_id": ver_a}),
                ("POST", f"/v1/jobs/{job_a}/cancel", None),
                ("GET", f"/v1/jobs/{job_b}", None),
                ("GET", f"/v1/jobs/{job_b}/events", None),
                ("POST", f"/v1/jobs/{job_b}/cancel", None),
                ("GET", f"/v1/jobs/{job_inst}", None),
                ("GET", f"/v1/jobs/{job_inst}/events", None),
                ("POST", f"/v1/jobs/{job_inst}/cancel", None),
                ("POST", f"/v1/jobs/{job_inst}/resume", None),
                ("GET", f"/v1/jobs/{job_ver}", None),
                ("GET", f"/v1/inference-profiles/{prof_secret}", None),
            ]
            for method, path, payload in forbidden_requests:
                resp = client.request(method, path, json=payload)
                assert resp.status_code == 403, (
                    f"{method} {path} returned {resp.status_code}: {resp.text}"
                )
                assert resp.json()["error"]["code"] == "PERMISSION_DENIED"
        finally:
            app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 4. B-P1-37: Synchronous 403 for unauthorized inference policy / profile
# ---------------------------------------------------------------------------


def test_b_p1_37_unauthorized_inference_policy_and_profile_return_403_synchronously(
    tmp_path: Path,
) -> None:
    app, _ = _setup_app(tmp_path)
    transport = FakeTransport()
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        runtime = build_model_runtime(app.state.container)
        assert runtime is not None
        runtime.swap_transport(transport)

        kb = client.post("/v1/kbs", json={"name": "Docs"}).json()["kb_id"]
        client.post(
            f"/v1/kbs/{kb}/documents",
            json={"kb_id": kb, "title": "Guide", "text": "Install guide body."},
        )
        prof_ok = _create_profile(client, profile_id="prof-ok")["profile_id"]
        prof_denied = _create_profile(client, profile_id="prof-denied")["profile_id"]
        session_id = client.post("/v1/sessions", json={}).json()["session_id"]

        app.dependency_overrides[scaffold_scope] = lambda: AccessScope(
            principal_id="local-operator",
            kb_ids=[kb],
            can_manage_kb=True,
            can_manage_models=True,
            allowed_policies=[InferencePolicy.LOCAL_ONLY],
            allowed_profile_ids=[prof_ok],
        )
        try:
            for bad_inference in (
                {"profile_id": prof_ok, "policy": "configured"},
                {"profile_id": prof_denied, "policy": "local_only"},
                {"policy": "configured"},
            ):
                s_resp = client.post(
                    "/v1/search",
                    json={"question": "Install", "inference": bad_inference},
                )
                assert s_resp.status_code == 403, (bad_inference, s_resp.status_code, s_resp.text)
                assert s_resp.json()["error"]["code"] == "PERMISSION_DENIED"

                p_resp = client.post(
                    "/v1/knowledge-selection/preview",
                    json={
                        "question": "Install",
                        "selection": {"mode": "auto"},
                        "inference": bad_inference,
                    },
                )
                assert p_resp.status_code == 403, (bad_inference, p_resp.status_code, p_resp.text)
                assert p_resp.json()["error"]["code"] == "PERMISSION_DENIED"

            # Submitting an answer with an unauthorized profile must fail 403 synchronously
            # and must NOT persist a pending/failed answer in the session.
            a_resp = client.post(
                f"/v1/sessions/{session_id}/answers",
                json={
                    "question": "Install",
                    "inference": {"profile_id": prof_denied, "policy": "local_only"},
                },
            )
            assert a_resp.status_code == 403, a_resp.text
            assert a_resp.json()["error"]["code"] == "PERMISSION_DENIED"
            assert client.get(f"/v1/sessions/{session_id}/history").json() == []
        finally:
            app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 5. B-P1-38: Atomic concurrent POST /v1/ask (session_id=None) with key
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b_p1_38_concurrent_ask_without_session_id_is_atomic(tmp_path: Path) -> None:
    db = tmp_path / "var" / "qa.sqlite3"
    await SQLiteStore(db).migrate("head")
    app = create_app(_make_settings(tmp_path))
    transport = FakeTransport()
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.get("/v1/kbs")).status_code == 200
        runtime = build_model_runtime(app.state.container)
        assert runtime is not None
        runtime.swap_transport(transport)
        await client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
        kb = (await client.post("/v1/kbs", json={"name": "产品"})).json()["kb_id"]
        await client.post(
            f"/v1/kbs/{kb}/documents",
            json={"kb_id": kb, "title": "指南", "text": "部署步骤：执行初始化脚本。"},
        )
        prof = (
            await client.post(
                "/v1/inference-profiles",
                json={
                    "roles": {
                        role: {
                            "model_id": "ollama-local:qwen3:8b",
                            "exact_tag": "qwen3:8b",
                            "digest": _DIGEST_A,
                            "identity_status": "resolved",
                            "runtime_target_id": "ollama-local",
                        }
                        for role in ("generator", "support_checker", "token_counter")
                    },
                    "policy_default": "local_only",
                },
            )
        ).json()
        chunk_id = (
            await client.post("/v1/search", json={"question": "部署步骤"})
        ).json()["hits"][0]["chunk_id"]
        sentence = json.dumps({"text": "执行初始化脚本。", "citation_ids": [chunk_id]})
        transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
            {"response": sentence + "\n", "done": True}
        ]

        async def do_ask():
            return await client.post(
                "/v1/ask",
                json={
                    "question": "部署步骤",
                    "inference": {"profile_id": prof["profile_id"], "policy": "local_only"},
                },
                headers={"Idempotency-Key": "concurrent-ask-key"},
            )

        responses = await asyncio.gather(*(do_ask() for _ in range(5)))
        for resp in responses:
            assert resp.status_code == 200, resp.text
        ids = {
            (r.json()["answer"]["session_id"], r.json()["answer"]["answer_id"])
            for r in responses
        }
        assert len(ids) == 1, f"expected single session/answer, got {ids}"
        assert transport.stream_calls == 1

        store = app.state.container.store
        assert store is not None
        session_count = (await store.fetchone("SELECT COUNT(*) AS c FROM sessions"))["c"]
        answer_count = (await store.fetchone("SELECT COUNT(*) AS c FROM answers"))["c"]
        assert session_count == 1
        assert answer_count == 1
    await app.state.container.store.close()


# ---------------------------------------------------------------------------
# 6. B-P1-39: Retry confirm_install on same preview after failed/cancelled job
# ---------------------------------------------------------------------------


def test_b_p1_39_retry_install_after_cancel_uses_fresh_job_id(tmp_path: Path) -> None:
    app, _ = _setup_app(tmp_path)
    transport = FakeTransport()
    transport.post_responses["http://127.0.0.1:11434/api/show"] = {
        "details": {"family": "bert"},
        "license": "MIT",
        "digest": _DIGEST_A,
    }
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A}]
    }
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        runtime = build_model_runtime(app.state.container)
        assert runtime is not None
        runtime.swap_transport(transport)

        preview = client.post(
            "/v1/model-installs/preview",
            json={"target_id": "ollama-local", "model_ref": "bge-m3:latest"},
        ).json()
        body = {
            "preview_id": preview["preview_id"],
            "preview_hash": preview["preview_hash"],
            "confirmed": True,
        }
        first = client.post(
            "/v1/model-installs", json=body, headers={"Idempotency-Key": "inst-1"}
        )
        assert first.status_code == 202, first.text
        first_job_id = first.json()["job_id"]

        cancelled = client.post(f"/v1/jobs/{first_job_id}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["state"] == "cancelled"

        # Retry the same unexpired preview with a new Idempotency-Key: must succeed with new job_id!
        second = client.post(
            "/v1/model-installs", json=body, headers={"Idempotency-Key": "inst-2"}
        )
        assert second.status_code == 202, second.text
        assert second.json()["job_id"] != first_job_id
        assert second.json()["state"] == "queued"


# ---------------------------------------------------------------------------
# 7. B-P1-40: Slash-containing Ollama model_id on GET & verify + static routes
# ---------------------------------------------------------------------------


def test_b_p1_40_slash_model_id_get_verify_and_static_routes(tmp_path: Path) -> None:
    app, _ = _setup_app(tmp_path)
    transport = FakeTransport()
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "hf.co/Qwen/Qwen2.5:latest", "digest": _DIGEST_A}]
    }
    transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
        {"response": "OK", "done": True}
    ]
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        runtime = build_model_runtime(app.state.container)
        assert runtime is not None
        runtime.swap_transport(transport)

        discovered = client.post(
            "/v1/models/discovery", json={"target_ids": ["ollama-local"]}
        )
        assert discovered.status_code == 202
        model_id = client.get("/v1/models").json()["items"][0]["model_id"]
        assert model_id == "ollama-local:hf.co/Qwen/Qwen2.5:latest"

        # Static routes remain unaffected by :path converter.
        assert client.get("/v1/models/capabilities").status_code == 200
        assert client.get("/v1/models/runtimes").status_code == 200

        # Both raw slash and percent-encoded slash work for GET and POST /verifications.
        encoded = model_id.replace("/", "%2F")
        for path_id in (model_id, encoded):
            fetched = client.get(f"/v1/models/{path_id}")
            assert fetched.status_code == 200, (path_id, fetched.text)
            assert fetched.json()["model_id"] == model_id

        verified = client.post(
            f"/v1/models/{model_id}/verifications",
            json={"roles": ["generator"]},
            headers={"Idempotency-Key": "slash-verify-1"},
        )
        assert verified.status_code == 202, verified.text
        assert verified.json()["state"] == "succeeded"
        job_id = verified.json()["job_id"]
        assert "/" not in job_id
        assert client.get(f"/v1/jobs/{job_id}").status_code == 200

        verified_encoded = client.post(
            f"/v1/models/{encoded}/verifications",
            json={"roles": ["generator"]},
            headers={"Idempotency-Key": "slash-verify-2"},
        )
        assert verified_encoded.status_code == 202, verified_encoded.text
        assert verified_encoded.json()["state"] == "succeeded"


# ---------------------------------------------------------------------------
# 8. B-P1-41: /v1/issues list, stats, and get enforce KB scope
# ---------------------------------------------------------------------------


def test_b_p1_41_issues_list_stats_and_get_enforce_kb_scope(tmp_path: Path) -> None:
    app, _ = _setup_app(tmp_path)
    transport = FakeTransport()
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        runtime = build_model_runtime(app.state.container)
        assert runtime is not None
        runtime.swap_transport(transport)
        client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
        profile = _create_profile(client)
        inference = {"profile_id": profile["profile_id"], "policy": "local_only"}

        kb_a = client.post("/v1/kbs", json={"name": "Alpha"}).json()["kb_id"]
        kb_b = client.post("/v1/kbs", json={"name": "Beta"}).json()["kb_id"]
        client.post(
            f"/v1/kbs/{kb_a}/documents",
            json={"kb_id": kb_a, "title": "A", "text": "Alpha fact 111."},
        )
        client.post(
            f"/v1/kbs/{kb_b}/documents",
            json={"kb_id": kb_b, "title": "B", "text": "Beta secret 222."},
        )

        def create_issue_for(kb_id: str, query: str, answer_text: str) -> str:
            hits = client.post(
                "/v1/search",
                json={
                    "question": query,
                    "selection": {"mode": "explicit", "targets": [{"kb_id": kb_id}]},
                },
            ).json()["hits"]
            sentence = json.dumps({"text": answer_text, "citation_ids": [hits[0]["chunk_id"]]})
            transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
                {"response": sentence + "\n", "done": True}
            ]
            ans = client.post(
                "/v1/ask",
                json={
                    "question": query,
                    "selection": {"mode": "explicit", "targets": [{"kb_id": kb_id}]},
                    "inference": inference,
                },
            ).json()["answer"]
            assert ans["status"] == "completed"
            assert (
                client.post(
                    f"/v1/answers/{ans['answer_id']}/feedback", json={"rating": "dislike"}
                ).status_code
                == 201
            )
            return next(
                item["issue_id"]
                for item in client.get("/v1/issues").json()
                if item["answer_id"] == ans["answer_id"]
            )

        issue_a = create_issue_for(kb_a, "Alpha fact", "Alpha fact 111.")
        issue_b = create_issue_for(kb_b, "Beta secret", "Beta secret 222.")

        # Revoke kb_b from scope: only issue_a may appear in list/stats, and issue_b is 403.
        app.dependency_overrides[scaffold_scope] = lambda: AccessScope(
            principal_id="local-operator",
            kb_ids=[kb_a],
            can_manage_kb=True,
            can_manage_models=True,
            allowed_policies=[InferencePolicy.LOCAL_ONLY],
            allowed_profile_ids=[profile["profile_id"]],
        )
        try:
            listed = client.get("/v1/issues", params={"include_stats": "true"})
            assert listed.status_code == 200, listed.text
            assert [item["issue_id"] for item in listed.json()] == [issue_a]
            stats = json.loads(listed.headers["x-issue-stats"])
            assert stats["total"] == 1

            assert client.get(f"/v1/issues/{issue_a}").status_code == 200
            denied_get = client.get(f"/v1/issues/{issue_b}")
            assert denied_get.status_code == 403
            assert denied_get.json()["error"]["code"] == "PERMISSION_DENIED"

            denied_resolve = client.patch(
                f"/v1/issues/{issue_b}",
                json={"status": "resolved", "note": "should be blocked"},
            )
            assert denied_resolve.status_code == 403
            assert denied_resolve.json()["error"]["code"] == "PERMISSION_DENIED"
        finally:
            app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 9. B-P1-42: Authorize before scan in _manifest_for & before diff in diff_versions
# ---------------------------------------------------------------------------


def test_b_p1_42_import_preview_and_version_diff_authorize_before_scan_or_diff(
    tmp_path: Path, monkeypatch
) -> None:
    secret_dir = tmp_path / "secret_src"
    secret_dir.mkdir()
    (secret_dir / "confidential.md").write_text("# Secret\n\nTop secret.\n", encoding="utf-8")

    app, _ = _setup_app(tmp_path, source_roots={"secret": secret_dir})
    with TestClient(app, raise_server_exceptions=False) as client:
        kb_pub = client.post("/v1/kbs", json={"name": "Public"}).json()["kb_id"]
        kb_sec = client.post("/v1/kbs", json={"name": "Secret"}).json()["kb_id"]
        client.post(
            f"/v1/kbs/{kb_pub}/documents",
            json={"kb_id": kb_pub, "title": "P", "text": "Public"},
        )
        client.post(
            f"/v1/kbs/{kb_sec}/documents",
            json={"kb_id": kb_sec, "title": "S", "text": "Secret"},
        )
        ver_pub = client.get(f"/v1/kbs/{kb_pub}/versions").json()[-1]["version_id"]
        ver_sec = client.get(f"/v1/kbs/{kb_sec}/versions").json()[-1]["version_id"]

        created_src = client.post(
            f"/v1/kbs/{kb_sec}/sources",
            json={
                "kb_id": kb_sec,
                "source_id": "src-sec",
                "kind": "local_root",
                "root_id": "secret",
                "display_name": "Secret dir",
                "revision": "r1",
            },
        )
        assert created_src.status_code == 201, created_src.text

        from kb_management.imports import ImportService
        from kb_management.versions import VersionService

        scan_calls = {"n": 0}
        diff_calls = {"n": 0}
        orig_scan = ImportService.scan
        orig_diff = VersionService.diff

        async def spy_scan(self, source, selection):
            scan_calls["n"] += 1
            return await orig_scan(self, source, selection)

        async def spy_diff(self, left, right):
            diff_calls["n"] += 1
            return await orig_diff(self, left, right)

        monkeypatch.setattr(ImportService, "scan", spy_scan)
        monkeypatch.setattr(VersionService, "diff", spy_diff)

        # Scope restricted to kb_pub only.
        app.dependency_overrides[scaffold_scope] = lambda: AccessScope(
            principal_id="local-operator",
            kb_ids=[kb_pub],
            can_manage_kb=True,
            can_manage_models=True,
        )
        try:
            # Unauthorized cross-KB source must return 403 WITHOUT scanning disk!
            denied_preview = client.post(
                f"/v1/kbs/{kb_pub}/imports/preview",
                json={"kb_id": kb_pub, "source_id": "src-sec"},
            )
            assert denied_preview.status_code == 403, denied_preview.text
            assert scan_calls["n"] == 0

            # Foreign snapshot in version-diff must return 422 WITHOUT calling versions.diff!
            bad_diff = client.get(
                f"/v1/kbs/{kb_pub}/version-diff",
                params={"left": ver_sec, "right": ver_pub},
            )
            assert bad_diff.status_code == 422, bad_diff.text
            assert diff_calls["n"] == 0
        finally:
            app.dependency_overrides.clear()

        # Even with full access, mismatched source.kb_id != request.kb_id rejects BEFORE scan!
        mismatch = client.post(
            f"/v1/kbs/{kb_pub}/imports/preview",
            json={"kb_id": kb_pub, "source_id": "src-sec"},
        )
        assert mismatch.status_code == 422, mismatch.text
        assert scan_calls["n"] == 0


# ---------------------------------------------------------------------------
# 10. B-P1-43: Answer events negative Last-Event-ID + JSON pagination > 200
# ---------------------------------------------------------------------------


def test_b_p1_43_answer_events_negative_cursor_and_json_pagination_over_200(
    tmp_path: Path,
) -> None:
    app, _ = _setup_app(tmp_path)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        session_id = client.post("/v1/sessions", json={}).json()["session_id"]

        assert client.portal is not None
        conv_repo = app.state.container.conversations
        assert conv_repo is not None

        async def seed_many_events() -> str:
            from qa_contracts.answers import SubmitAnswer
            from qa_contracts.models import EffectiveInference, InferenceSelection
            from qa_contracts.selection import AutoSelection

            ans = await conv_repo.accept_answer(
                session_id,
                SubmitAnswer(question="many events"),
                AutoSelection(),
                1,
                EffectiveInference(
                    selection=InferenceSelection(), profile_revision="r1", source="request"
                ),
                1,
                "",
                "",
            )
            for seq in range(1, 205):
                await conv_repo.append_event(
                    ans.answer_id,
                    AnswerEvent(
                        answer_id=ans.answer_id,
                        session_id=session_id,
                        seq=seq,
                        event="answer.delta",
                        data={"sentence_id": f"s{seq}", "text": "x", "citation_ids": ["c1"]},
                    ),
                )
            done_ans = ans.model_copy(update={"status": AnswerTerminal.COMPLETED, "text": "done"})
            await conv_repo.finalize_answer_with_event(
                ans.answer_id,
                done_ans,
                AnswerTerminal.PENDING.value,
                AnswerEvent(
                    answer_id=ans.answer_id,
                    session_id=session_id,
                    seq=205,
                    event="answer.completed",
                    data={"answer": done_ans.model_dump(mode="json")},
                ),
            )
            return ans.answer_id

        answer_id = client.portal.call(seed_many_events)

        # Negative Last-Event-ID is 422 in both JSON and SSE modes.
        neg_json = client.get(
            f"/v1/answers/{answer_id}/events", headers={"Last-Event-ID": "-1"}
        )
        assert neg_json.status_code == 422
        assert neg_json.json()["error"]["code"] == "VALIDATION_FAILED"
        neg_sse = client.get(
            f"/v1/answers/{answer_id}/events",
            headers={"Last-Event-ID": "-5", "Accept": "text/event-stream"},
        )
        assert neg_sse.status_code == 422

        # JSON replay paginates all 205 events including the terminal event.
        replayed = client.get(f"/v1/answers/{answer_id}/events")
        assert replayed.status_code == 200, replayed.text
        items = replayed.json()
        assert len(items) == 205
        assert [e["id"] for e in items] == list(range(1, 206))
        assert items[-1]["event"] == "answer.completed"

        # Resuming after 200 returns 201..205.
        tail = client.get(
            f"/v1/answers/{answer_id}/events", headers={"Last-Event-ID": "200"}
        ).json()
        assert [e["id"] for e in tail] == [201, 202, 203, 204, 205]


# ---------------------------------------------------------------------------
# 11. B-P2-25: Reader CSP, balanced link stack, _MAX_RENDER_CHARS, OpenAPI
# ---------------------------------------------------------------------------


def test_b_p2_25_reader_csp_link_stack_truncation_and_openapi(
    tmp_path: Path, monkeypatch
) -> None:
    expected_csp = (
        "default-src 'none'; style-src 'unsafe-inline'; img-src 'none';"
        " base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )

    # 1) Balanced link stack: relative & javascript links emit NO orphan </a>.
    md = "[ok](https://example.com) and [rel](./sibling.md) and [bad](javascript:alert(1))"
    page = document_view.render_reader_page(
        title="Links",
        meta="m",
        projection_text=md,
        reading_format="markdown",
        context=CitationReadingContext(status="unavailable"),
    )
    assert '<a href="https://example.com" rel="noopener noreferrer">ok</a>' in page.html
    assert "rel" in page.html and "bad" in page.html
    assert page.html.count("<a ") == 1
    assert page.html.count("</a>") == 1

    # 2) _MAX_RENDER_CHARS truncates cleanly with localized notice.
    monkeypatch.setattr(document_view, "_MAX_RENDER_CHARS", 40)
    big = document_view.render_reader_page(
        title="Huge",
        meta="m",
        projection_text="A" * 200,
        reading_format="text",
        context=CitationReadingContext(status="unavailable"),
    )
    assert "已截断" in big.html
    assert "A" * 40 in big.html
    assert "A" * 60 not in big.html

    # 3) CSP header on BOTH /v1/documents/{id}/read and /v1/answers/{id}/citations/{cid}/document,
    #    plus OpenAPI response content types and format enum.
    app, _ = _setup_app(tmp_path)
    transport = FakeTransport()
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    schema = app.openapi()
    cit_doc_op = schema["paths"]["/v1/answers/{answer_id}/citations/{citation_id}/document"]["get"]
    content_types = cit_doc_op["responses"]["200"]["content"]
    assert "text/html" in content_types
    assert "text/markdown" in content_types
    fmt_param = next(p for p in cit_doc_op["parameters"] if p["name"] == "format")
    assert set(fmt_param["schema"]["enum"]) == {"html", "markdown"}

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        runtime = build_model_runtime(app.state.container)
        assert runtime is not None
        runtime.swap_transport(transport)
        client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
        profile = _create_profile(client)
        kb = client.post("/v1/kbs", json={"name": "Read"}).json()["kb_id"]
        doc_id = client.post(
            f"/v1/kbs/{kb}/documents",
            json={"kb_id": kb, "title": "Doc", "text": "# Title\n\nSecret line 42.\n"},
        ).json()["document_id"]
        rev_id = client.get(f"/v1/documents/{doc_id}").json()["revision"]["revision_id"]

        doc_page = client.get(f"/v1/documents/{doc_id}/read", params={"revision_id": rev_id})
        assert doc_page.status_code == 200
        assert doc_page.headers["content-security-policy"] == expected_csp

        chunk_id = client.post("/v1/search", json={"question": "Secret line"}).json()["hits"][0][
            "chunk_id"
        ]
        sentence = json.dumps({"text": "Secret line 42.", "citation_ids": [chunk_id]})
        transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
            {"response": sentence + "\n", "done": True}
        ]
        ans = client.post(
            "/v1/ask",
            json={
                "question": "Secret line",
                "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
            },
        ).json()["answer"]
        cid = ans["citations"][0]["citation_id"]
        cit_page = client.get(f"/v1/answers/{ans['answer_id']}/citations/{cid}/document")
        assert cit_page.status_code == 200
        assert cit_page.headers["content-security-policy"] == expected_csp


# ---------------------------------------------------------------------------
# 12. B-P2-26: Stale worker exits silently after preemption + async lifespan close
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b_p2_26_stale_worker_after_lease_preemption_does_not_raise_conflict() -> None:
    stale_job = Job(
        job_id="imp-1",
        kind=JobKind.IMPORT,
        state=JobState.RUNNING,
        revision=2,
        worker_id="worker-old",
        lease_until=datetime.now(UTC) - timedelta(seconds=10),
    )
    taken_over_job = stale_job.model_copy(
        update={
            "revision": 4,
            "worker_id": "worker-new",
            "lease_until": datetime.now(UTC) + timedelta(minutes=2),
        }
    )

    class FakeJobs:
        def __init__(self) -> None:
            self.current = taken_over_job
            self.events: list[object] = []

        async def get(self, job_id: str) -> Job:
            return self.current

        async def payload(self, job_id: str) -> dict[str, Any]:
            return {"source_id": "s1", "stage": False}

        async def update_with_event(self, *args, **kwargs):
            raise AssertionError("stale worker must never write after preemption")

    class FakeSources:
        async def get(self, source_id: str):
            raise Conflict("skip", "skip")

    class FakeImports:
        async def execute(self, job, *, files, should_cancel):
            return type(
                "Outcome",
                (),
                {
                    "cancelled": False,
                    "failed": False,
                    "snapshot": type("Snap", (), {"version_id": "v1", "kb_id": "kb1"})(),
                    "diagnostics": [],
                    "reason": None,
                },
            )()

    class FakeTx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeStore:
        def transaction(self):
            return FakeTx()

    bundle = type(
        "Bundle",
        (),
        {"sources": FakeSources(), "imports": FakeImports(), "store": FakeStore()},
    )()
    jobs = FakeJobs()

    async def cancelled() -> bool:
        return True

    # Must return cleanly without raising Conflict!
    result = await worker._execute_claimed_job(bundle, jobs, stale_job, cancelled)
    assert result == "imp-1"
    assert jobs.current.worker_id == "worker-new"
    assert jobs.current.state == JobState.RUNNING


def test_b_p2_26_lifespan_shutdown_awaits_store_close(tmp_path: Path) -> None:
    app, _ = _setup_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/v1/kbs").status_code == 200
        assert app.state.container.opened is True
        assert app.state.container.store is not None
        assert app.state.container.store.opened is True
    # After lifespan exit, the SQLite connection must already be closed (no unawaited task).
    assert app.state.container.opened is False
    assert app.state.container.store.opened is False
    assert app.state.container._closed is True


# ---------------------------------------------------------------------------
# 13. B-P2-28: chunk_overlap=0, cold capabilities, --reload factory, compat 501
# ---------------------------------------------------------------------------


def test_b_p2_28_run_py_preserves_zero_chunk_overlap(monkeypatch, tmp_path: Path) -> None:
    from scripts import run as launcher

    monkeypatch.setattr(launcher, "probe_ollama", lambda url: None)
    monkeypatch.setattr(
        launcher,
        "base_environ",
        lambda: {"QA_MODE": "operational", "QA_DATA_DIR": str(tmp_path)},
    )
    args_cli = argparse.Namespace(
        scaffold=False,
        data_dir=str(tmp_path),
        api_port=8000,
        chunk_target=100,
        chunk_overlap=0,
        no_ollama=True,
        ollama_url=None,
    )
    env_cli = launcher.service_env(args_cli)
    assert env_cli["QA_CHUNK_TARGET_TOKENS"] == "100"
    assert env_cli["QA_CHUNK_OVERLAP_TOKENS"] == "0"

    monkeypatch.setattr(
        launcher,
        "base_environ",
        lambda: {
            "QA_MODE": "operational",
            "QA_DATA_DIR": str(tmp_path),
            "QA_CHUNK_TARGET_TOKENS": "80",
            "QA_CHUNK_OVERLAP_TOKENS": "0",
        },
    )
    args_env = argparse.Namespace(
        scaffold=False,
        data_dir=str(tmp_path),
        api_port=8000,
        chunk_target=None,
        chunk_overlap=None,
        no_ollama=True,
        ollama_url=None,
    )
    env_from_var = launcher.service_env(args_env)
    assert env_from_var["QA_CHUNK_TARGET_TOKENS"] == "80"
    assert env_from_var["QA_CHUNK_OVERLAP_TOKENS"] == "0"


def test_b_p2_28_cold_start_model_capabilities_populates_verified_versions(
    tmp_path: Path,
) -> None:
    app1, settings = _setup_app(tmp_path)
    transport = FakeTransport()
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {"models": []}
    with TestClient(app1) as client1:
        assert client1.get("/v1/kbs").status_code == 200
        runtime = build_model_runtime(app1.state.container)
        assert runtime is not None
        runtime.swap_transport(transport)
        assert (
            client1.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]}).status_code
            == 202
        )

    # Fresh app (cold start, container.opened is False): /v1/models/capabilities must open & read!
    app2 = create_app(settings)
    assert app2.state.container.opened is False
    with TestClient(app2) as client2:
        caps = client2.get("/v1/models/capabilities")
        assert caps.status_code == 200, caps.text
        assert caps.json()["runtimes"][0]["verified_versions"] == ["0.17.5"]


def test_b_p2_28_qa_api_reload_passes_factory_import_string(monkeypatch) -> None:
    import uvicorn

    from qa_service import __main__ as qa_main

    captured: dict[str, Any] = {}

    def fake_run(app_target, **kwargs):
        captured["target"] = app_target
        captured["kwargs"] = kwargs

    monkeypatch.setattr(uvicorn, "run", fake_run)
    qa_main.main(["--reload", "--host", "127.0.0.1", "--port", "8123"])
    assert captured["target"] == "qa_service.app:create_app"
    assert captured["kwargs"]["factory"] is True
    assert captured["kwargs"]["reload"] is True
    assert captured["kwargs"]["port"] == 8123


def test_b_p2_28_openai_compat_scaffold_returns_501_for_named_kb() -> None:
    app = create_app(Settings(mode="scaffold"))
    with TestClient(app, raise_server_exceptions=False) as client:
        for model_name in ("kb:auto", "kb:test"):
            resp = client.post(
                "/v1/openai/chat/completions",
                json={
                    "model": model_name,
                    "messages": [{"role": "user", "content": "hello"}],
                },
            )
            assert resp.status_code == 501, (model_name, resp.status_code, resp.text)
            assert resp.json()["error"]["code"] == "feature_not_implemented"


# ---------------------------------------------------------------------------
# Wave 4B surgical audit fixes (1-to-1 regressions)
# ---------------------------------------------------------------------------


def test_w4b_event_seq_upper_bound_rejects_int64_overflow_with_422(
    tmp_path: Path,
) -> None:
    """W4B-1 (residual on B-P1-43): Last-Event-ID > int64 max returns 422, not 500."""
    max_seq = (1 << 63) - 1
    app, _ = _setup_app(tmp_path)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        kb_id = client.post("/v1/kbs", json={"name": "EventsKB"}).json()["kb_id"]
        session_id = client.post("/v1/sessions", json={}).json()["session_id"]

        assert client.portal is not None
        conv_repo = app.state.container.conversations
        jobs = app.state.container.jobs
        assert conv_repo is not None and jobs is not None

        async def seed() -> tuple[str, str]:
            from qa_contracts.answers import SubmitAnswer
            from qa_contracts.models import EffectiveInference, InferenceSelection
            from qa_contracts.selection import AutoSelection

            ans = await conv_repo.accept_answer(
                session_id,
                SubmitAnswer(question="overflow test"),
                AutoSelection(),
                1,
                EffectiveInference(
                    selection=InferenceSelection(), profile_revision="r1", source="request"
                ),
                1,
                "",
                "",
            )
            done_ans = ans.model_copy(update={"status": AnswerTerminal.COMPLETED, "text": "ok"})
            await conv_repo.finalize_answer_with_event(
                ans.answer_id,
                done_ans,
                AnswerTerminal.PENDING.value,
                AnswerEvent(
                    answer_id=ans.answer_id,
                    session_id=session_id,
                    seq=1,
                    event="answer.completed",
                    data={"answer": done_ans.model_dump(mode="json")},
                ),
            )
            job = await jobs.enqueue(
                JobCommand(kind=JobKind.IMPORT, payload={"kb_id": kb_id}),
                "w4b-overflow-job",
            )
            await jobs.update(job.model_copy(update={"state": JobState.CANCELLED}), job.revision)
            return ans.answer_id, job.job_id

        answer_id, job_id = client.portal.call(seed)

        for endpoint in (
            f"/v1/answers/{answer_id}/events",
            f"/v1/jobs/{job_id}/events",
        ):
            for bad_cursor in (
                "-1",
                str(max_seq + 1),
                "99999999999999999999999999",
                "9" * 5000,
            ):
                for headers in (
                    {"Last-Event-ID": bad_cursor},
                    {"Last-Event-ID": bad_cursor, "Accept": "text/event-stream"},
                ):
                    resp = client.get(endpoint, headers=headers)
                    assert resp.status_code == 422, (endpoint, bad_cursor, resp.status_code)
                    assert resp.json()["error"]["code"] == "VALIDATION_FAILED"

            # Exact SQLite signed int64 max is accepted without OverflowError.
            ok_json = client.get(endpoint, headers={"Last-Event-ID": str(max_seq)})
            assert ok_json.status_code == 200, (endpoint, ok_json.text)
            assert ok_json.json() == []
            ok_sse = client.get(
                endpoint,
                headers={"Last-Event-ID": str(max_seq), "Accept": "text/event-stream"},
            )
            assert ok_sse.status_code == 200


def test_w4b_retest_revoked_kb_with_stale_expected_revision_returns_403_not_409(
    tmp_path: Path,
) -> None:
    """W4B-3: FeedbackService.retest authorizes before checking expected_issue_revision."""
    app, _ = _setup_app(tmp_path)
    transport = FakeTransport()
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        runtime = build_model_runtime(app.state.container)
        assert runtime is not None
        runtime.swap_transport(transport)
        client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
        profile = _create_profile(client)
        inference = {"profile_id": profile["profile_id"], "policy": "local_only"}

        kb_allowed = client.post("/v1/kbs", json={"name": "Allowed"}).json()["kb_id"]
        kb_secret = client.post("/v1/kbs", json={"name": "Secret"}).json()["kb_id"]
        client.post(
            f"/v1/kbs/{kb_secret}/documents",
            json={"kb_id": kb_secret, "title": "S", "text": "Classified token ZETA-7."},
        )
        hits = client.post(
            "/v1/search",
            json={
                "question": "Classified token",
                "selection": {"mode": "explicit", "targets": [{"kb_id": kb_secret}]},
            },
        ).json()["hits"]
        sentence = json.dumps(
            {"text": "Classified token ZETA-7.", "citation_ids": [hits[0]["chunk_id"]]}
        )
        transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
            {"response": sentence + "\n", "done": True}
        ]
        ans = client.post(
            "/v1/ask",
            json={
                "question": "Classified token",
                "selection": {"mode": "explicit", "targets": [{"kb_id": kb_secret}]},
                "inference": inference,
            },
        ).json()["answer"]
        assert ans["status"] == "completed"
        assert (
            client.post(
                f"/v1/answers/{ans['answer_id']}/feedback", json={"rating": "dislike"}
            ).status_code
            == 201
        )
        issue = client.get("/v1/issues").json()[0]
        assert issue["revision"] == 0

        # Revoke kb_secret: passing a bogus expected_issue_revision must return 403,
        # never 409 CONFLICT leaking the current revision number.
        app.dependency_overrides[scaffold_scope] = lambda: AccessScope(
            principal_id="local-operator",
            kb_ids=[kb_allowed],
            can_manage_kb=True,
            can_manage_models=True,
            allowed_policies=[InferencePolicy.LOCAL_ONLY],
            allowed_profile_ids=[profile["profile_id"]],
        )
        try:
            for probe_rev in (999, issue["revision"]):
                resp = client.post(
                    f"/v1/issues/{issue['issue_id']}/retest",
                    json={"expected_issue_revision": probe_rev, "inference": inference},
                )
                assert resp.status_code == 403, (probe_rev, resp.status_code, resp.text)
                assert resp.json()["error"]["code"] == "PERMISSION_DENIED"
                assert "issue revision" not in resp.text
        finally:
            app.dependency_overrides.clear()

        # When authorized, a mismatched expected_issue_revision still returns 409 CONFLICT.
        stale_authorized = client.post(
            f"/v1/issues/{issue['issue_id']}/retest",
            json={"expected_issue_revision": 999, "inference": inference},
        )
        assert stale_authorized.status_code == 409, stale_authorized.text
        assert stale_authorized.json()["error"]["code"] == "CONFLICT"


def test_w4b_accept_profile_id_none_with_disallowed_policy_returns_403(
    tmp_path: Path,
) -> None:
    """W4B-4: accept() enforces inference policy before 503 missing-profile check."""
    app, _ = _setup_app(tmp_path)
    transport = FakeTransport()
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        runtime = build_model_runtime(app.state.container)
        assert runtime is not None
        runtime.swap_transport(transport)

        kb = client.post("/v1/kbs", json={"name": "PolicyKB"}).json()["kb_id"]
        client.post(
            f"/v1/kbs/{kb}/documents",
            json={"kb_id": kb, "title": "Doc", "text": "Local policy text."},
        )
        prof_ok = _create_profile(client, profile_id="prof-local")["profile_id"]
        session_id = client.post("/v1/sessions", json={}).json()["session_id"]

        app.dependency_overrides[scaffold_scope] = lambda: AccessScope(
            principal_id="local-operator",
            kb_ids=[kb],
            can_manage_kb=True,
            can_manage_models=True,
            allowed_policies=[InferencePolicy.LOCAL_ONLY],
            allowed_profile_ids=[prof_ok],
        )
        try:
            # Disallowed policy with profile_id=None returns 403 synchronously on
            # BOTH /v1/sessions/{id}/answers and /v1/ask (matching /v1/search & preview).
            sub_resp = client.post(
                f"/v1/sessions/{session_id}/answers",
                json={
                    "question": "Local policy",
                    "inference": {"profile_id": None, "policy": "configured"},
                },
            )
            assert sub_resp.status_code == 403, sub_resp.text
            assert sub_resp.json()["error"]["code"] == "PERMISSION_DENIED"

            ask_resp = client.post(
                "/v1/ask",
                json={
                    "question": "Local policy",
                    "session_id": session_id,
                    "inference": {"profile_id": None, "policy": "configured"},
                },
            )
            assert ask_resp.status_code == 403, ask_resp.text
            assert ask_resp.json()["error"]["code"] == "PERMISSION_DENIED"
            assert client.get(f"/v1/sessions/{session_id}/history").json() == []

            # Allowed policy with profile_id=None still returns 503 PROVIDER_UNAVAILABLE.
            missing_profile = client.post(
                f"/v1/sessions/{session_id}/answers",
                json={
                    "question": "Local policy",
                    "inference": {"profile_id": None, "policy": "local_only"},
                },
            )
            assert missing_profile.status_code == 503, missing_profile.text
            assert missing_profile.json()["error"]["code"] == "PROVIDER_UNAVAILABLE"
        finally:
            app.dependency_overrides.clear()


def test_w4c_accept_disallowed_policy_returns_403_even_without_model_runtime(
    tmp_path: Path,
) -> None:
    """W4C: accept() returns 403 for disallowed policy even when model_service is None."""
    app, _ = _setup_app(tmp_path)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        # Ensure no model runtime is configured.
        app.state.container.conversations._model_service = None
        kb = client.post("/v1/kbs", json={"name": "NoRuntimeKB"}).json()["kb_id"]
        session_id = client.post("/v1/sessions", json={}).json()["session_id"]

        app.dependency_overrides[scaffold_scope] = lambda: AccessScope(
            principal_id="local-operator",
            kb_ids=[kb],
            can_manage_kb=True,
            can_manage_models=True,
            allowed_policies=[InferencePolicy.LOCAL_ONLY],
        )
        try:
            for endpoint, payload in (
                (
                    f"/v1/sessions/{session_id}/answers",
                    {
                        "question": "hello",
                        "inference": {"profile_id": None, "policy": "configured"},
                    },
                ),
                (
                    "/v1/ask",
                    {
                        "question": "hello",
                        "session_id": session_id,
                        "inference": {"profile_id": None, "policy": "configured"},
                    },
                ),
            ):
                resp = client.post(endpoint, json=payload)
                assert resp.status_code == 403, (endpoint, resp.status_code, resp.text)
                assert resp.json()["error"]["code"] == "PERMISSION_DENIED"
        finally:
            app.dependency_overrides.clear()
