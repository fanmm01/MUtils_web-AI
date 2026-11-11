"""Regressions for the independent backend review of 2026-11-08.

Each test names the review finding it locks down. They are HTTP- or
repository-level where the defect was observed, so the real wiring is covered
instead of a fake that could reproduce the same mistake.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qa_contracts.errors import Conflict
from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import ChunkingSettings, Settings

_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64


class Transport:
    """Fake Ollama that answers exactly the recorded endpoints."""

    def __init__(self) -> None:
        self.get_responses: dict[str, Mapping[str, Any]] = {}
        self.post_responses: dict[str, Mapping[str, Any]] = {}
        self.stream_responses: dict[str, list[Mapping[str, Any]]] = {}
        self.post_calls: list[tuple[str, Mapping[str, Any]]] = []

    async def get(self, url: str) -> Mapping[str, Any]:
        from qa_contracts.errors import ProviderUnavailable

        if url not in self.get_responses:
            raise ProviderUnavailable("unrecorded fake request")
        return self.get_responses[url]

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        from qa_contracts.errors import ProviderUnavailable

        self.post_calls.append((url, body))
        if url not in self.post_responses:
            raise ProviderUnavailable("unrecorded fake request")
        return self.post_responses[url]

    async def _stream(self, url: str, body: Mapping[str, Any]):
        from qa_contracts.errors import ProviderUnavailable

        if url not in self.stream_responses:
            raise ProviderUnavailable("unrecorded fake request")
        for item in self.stream_responses[url]:
            yield item

    def stream_json(
        self, url: str, body: Mapping[str, Any]
    ) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


@pytest.fixture()
def api(tmp_path: Path):
    database = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(database).migrate("head"))
    app = create_app(
        Settings(
            mode="operational",
            data_dir=tmp_path / "var",
            runtime_targets=[
                {"target_id": "ollama-local", "kind": "ollama", "display_name": "local"}
            ],
            runtime_endpoints={"ollama-local": "http://127.0.0.1:11434"},
            chunking=ChunkingSettings(target_tokens=120, overlap_tokens=20),
        )
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        from qa_service.models import build_model_runtime

        service = build_model_runtime(app.state.container)
        assert service is not None
        transport = Transport()
        service.swap_transport(transport)
        yield client, transport


def _document(client: TestClient, kb_id: str, text: str = "安装步骤：运行安装程序。") -> dict:
    response = client.post(
        f"/v1/kbs/{kb_id}/documents",
        json={"kb_id": kb_id, "title": "安装", "text": text},
    )
    assert response.status_code == 202, response.text
    return response.json()


def _import_client(tmp_path: Path) -> TestClient:
    """A client with a migrated DB, one KB and one upload source."""
    database = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(database).migrate("head"))
    app = create_app(
        Settings(
            mode="operational",
            data_dir=tmp_path / "var",
            chunking=ChunkingSettings(target_tokens=120, overlap_tokens=20),
        )
    )
    client = TestClient(app, raise_server_exceptions=False)
    client.__enter__()
    assert client.get("/v1/kbs").status_code == 200
    kb = client.post("/v1/kbs", json={"name": "导入", "description": "d"}).json()
    source = client.post(
        f"/v1/kbs/{kb['kb_id']}/sources",
        json={
            "source_id": "src_publish",
            "kb_id": kb["kb_id"],
            "kind": "upload",
            "display_name": "upload",
            "revision": "r1",
        },
    )
    assert source.status_code == 201, source.text
    return client, kb["kb_id"]


def _kb(client: TestClient, name: str = "产品") -> dict:
    response = client.post("/v1/kbs", json={"name": name, "description": name})
    assert response.status_code == 201, response.text
    return response.json()


# -- finding 1: revoking a KB closes its historical answers ------------------


def test_reading_a_history_turn_requires_the_current_grant(api) -> None:
    """§3.2.6: revoking access must also hide old answers, not only new reads."""
    client, _transport = api
    kb = _kb(client)
    _document(client, kb["kb_id"])
    session = client.post("/v1/sessions", json={"selection": {"mode": "auto"}}).json()

    repository = client.app.state.container.conversations
    from qa_contracts.answers import SubmitAnswer
    from qa_contracts.models import EffectiveInference, InferenceSelection
    from qa_contracts.selection import ExplicitSelection, HistoryPolicy, KBTarget

    version = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()[-1]
    selection = ExplicitSelection(
        targets=[KBTarget(kb_id=kb["kb_id"], version_id=version["version_id"])]
    )

    async def seed() -> str:
        session_id = session["session_id"]
        stored = await repository.get_session(session_id)
        await repository.update_selection(
            session_id, selection, HistoryPolicy.RESET_ON_SCOPE_CHANGE, stored.scope_revision
        )
        answer = await repository.accept_answer(
            session_id,
            SubmitAnswer(question="安装步骤"),
            selection,
            stored.scope_revision + 1,
            EffectiveInference(
                selection=InferenceSelection(), profile_revision="rev", source="request"
            ),
            stored.inference_revision,
            "",
            "",
        )
        from qa_contracts.answers import AnswerTerminal

        completed = answer.model_copy(
            update={
                "status": AnswerTerminal.COMPLETED,
                "text": "安装步骤：运行安装程序。",
                "resolved_scope": __import__(
                    "qa_contracts.selection", fromlist=["ResolvedScope"]
                ).ResolvedScope(
                    scope_id="scope1",
                    targets=[
                        __import__(
                            "qa_contracts.selection", fromlist=["PinnedKBTarget"]
                        ).PinnedKBTarget(
                            kb_id=kb["kb_id"], version_id=version["version_id"]
                        )
                    ],
                ),
            }
        )
        await repository.finalize_answer(answer.answer_id, completed, "pending")
        return answer.answer_id

    answer_id = asyncio.run(seed())
    history = client.get(f"/v1/sessions/{session['session_id']}/history")
    assert history.status_code == 200, history.text
    assert [turn["answer_id"] for turn in history.json()] == [answer_id]

    # SQLite is the server's allow-list source; emptying it models a revoked
    # grant without reaching into the request layer.
    async def revoke() -> None:
        store = client.app.state.container.store
        await store.execute(
            "UPDATE kbs SET active_version_id = active_version_id WHERE kb_id = ?",
            (kb["kb_id"],),
        )
        await store.execute("DELETE FROM kbs WHERE kb_id = ?", (kb["kb_id"],))

    asyncio.run(revoke())
    history = client.get(f"/v1/sessions/{session['session_id']}/history")
    assert history.status_code == 200, history.text
    assert history.json() == [], "a revoked base must not keep its old turn readable"
    detail = client.get(f"/v1/answers/{answer_id}")
    assert detail.status_code == 403, detail.text
    events = client.get(f"/v1/answers/{answer_id}/events")
    assert events.status_code == 403, events.text


# -- finding 3: roles are verified only when actually exercised --------------


def test_roles_without_a_model_call_are_not_reported_verified(api) -> None:
    """A role is never *verified* by a probe that never calls the model.

    Round 2 (N4) refined this: ``support_checker``/``token_counter``/``reranker``
    are served by deterministic local adapters, so they are neither verified
    against the model nor failures — they are reported as locally adapted, which
    keeps them bindable in a profile.
    """
    client, transport = api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    model_id = client.get("/v1/models").json()["items"][0]["model_id"]
    transport.post_responses["http://127.0.0.1:11434/api/embed"] = {
        "embeddings": [[1.0]]
    }
    response = client.post(
        f"/v1/models/{model_id}/verifications",
        json={"roles": ["embedder", "support_checker", "reranker", "token_counter"]},
        headers={"Idempotency-Key": "roles-only-real"},
    )
    assert response.status_code == 202, response.text
    assert response.json()["state"] == "succeeded"
    stored = client.get(f"/v1/models/{model_id}").json()
    assert stored["verified_roles"] == ["embedder"]
    assert set(stored["locally_adapted_roles"]) == {
        "support_checker",
        "reranker",
        "token_counter",
    }
    # The skipped roles are reported for what they are, never as verified.
    diagnostics = {
        item["relative_path"]: item["status"] for item in response.json()["diagnostics"]
    }
    assert diagnostics == {
        "support_checker": "skipped",
        "reranker": "skipped",
        "token_counter": "skipped",
    }


# -- finding 7: rediscovery preserves verification for the same bytes --------


def test_rediscovery_keeps_roles_verified_for_the_same_digest(api) -> None:
    client, transport = api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    model_id = client.get("/v1/models").json()["items"][0]["model_id"]
    transport.post_responses["http://127.0.0.1:11434/api/embed"] = {
        "embeddings": [[1.0]]
    }
    client.post(
        f"/v1/models/{model_id}/verifications",
        json={"roles": ["embedder"]},
        headers={"Idempotency-Key": "keep-role"},
    )
    assert client.get(f"/v1/models/{model_id}").json()["verified_roles"] == ["embedder"]

    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    assert (
        client.get(f"/v1/models/{model_id}").json()["verified_roles"] == ["embedder"]
    ), "rediscovery of the same digest must not erase the verification"

    # A different digest is a different model: the old verification is cleared.
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_B}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    assert client.get(f"/v1/models/{model_id}").json()["verified_roles"] == []


# -- finding 13: per-role verification keeps untested roles ------------------


def test_a_second_role_verification_keeps_roles_it_did_not_retest(api) -> None:
    client, transport = api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    model_id = client.get("/v1/models").json()["items"][0]["model_id"]
    transport.post_responses["http://127.0.0.1:11434/api/embed"] = {
        "embeddings": [[1.0]]
    }
    transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
        {"response": "OK", "done": True}
    ]
    client.post(
        f"/v1/models/{model_id}/verifications",
        json={"roles": ["embedder"]},
        headers={"Idempotency-Key": "embedder-only"},
    )
    client.post(
        f"/v1/models/{model_id}/verifications",
        json={"roles": ["generator"]},
        headers={"Idempotency-Key": "generator-only"},
    )
    assert set(client.get(f"/v1/models/{model_id}").json()["verified_roles"]) == {
        "embedder",
        "generator",
    }, "a generator-only run must not erase the earlier embedder verification"


# -- finding 14: verify idempotency and terminal events ----------------------


def test_verify_key_reuse_is_a_conflict_and_terminal_event_is_persisted(api) -> None:
    client, transport = api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [
            {"name": "qwen3:8b", "digest": _DIGEST_A},
            {"name": "bge-m3:latest", "digest": _DIGEST_A},
        ]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    models = client.get("/v1/models").json()["items"]
    generator = next(item for item in models if item["exact_tag"] == "qwen3:8b")
    embedder = next(item for item in models if item["exact_tag"] == "bge-m3:latest")
    transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
        {"response": "OK", "done": True}
    ]
    transport.post_responses["http://127.0.0.1:11434/api/embed"] = {
        "embeddings": [[1.0]]
    }
    first = client.post(
        f"/v1/models/{generator['model_id']}/verifications",
        json={"roles": ["generator"]},
        headers={"Idempotency-Key": "shared"},
    )
    assert first.status_code == 202, first.text
    events = client.get(f"/v1/jobs/{first.json()['job_id']}/events").json()
    assert [item["event"] for item in events] == ["job.completed"], events

    reused = client.post(
        f"/v1/models/{embedder['model_id']}/verifications",
        json={"roles": ["embedder"]},
        headers={"Idempotency-Key": "shared"},
    )
    assert reused.status_code == 409, reused.text
    assert reused.json()["error"]["code"] == "CONFLICT"
    # The first verification was not overwritten by the rejected request.
    assert client.get(f"/v1/models/{generator['model_id']}").json()[
        "verified_roles"
    ] == ["generator"]
    assert client.get(f"/v1/models/{embedder['model_id']}").json()["verified_roles"] == []


# -- finding 8: SSE handles persisted v2 job events -------------------------


def test_job_sse_streams_a_persisted_v2_event(api) -> None:
    client, _transport = api
    from qa_contracts.operations import JobCommand, JobEventV2, JobKind

    jobs = client.app.state.container.jobs
    assert jobs is not None

    async def seed() -> str:
        job = await jobs.enqueue(
            JobCommand(kind=JobKind.IMPORT, payload={"kind": "import"}), "v2-sse"
        )
        await jobs.append_event(
            job.job_id,
            JobEventV2(
                job_id=job.job_id,
                seq=1,
                event="job.cancel_requested",
                diagnostic="cancellation requested",
            ),
        )
        await jobs.append_event(
            job.job_id,
            JobEventV2(
                job_id=job.job_id,
                seq=2,
                event="job.cancelled",
                diagnostic="worker stopped",
            ),
        )
        return job.job_id

    job_id = asyncio.run(seed())
    response = client.get(
        f"/v1/jobs/{job_id}/events", headers={"Accept": "text/event-stream"}
    )
    assert response.status_code == 200, response.text
    assert "event: job.cancel_requested" in response.text
    assert "event: job.cancelled" in response.text


# -- finding 9: SSE follows a running job instead of closing early ----------


def test_job_sse_follows_progress_written_after_the_stream_started(api) -> None:
    client, _transport = api
    from qa_contracts.operations import JobCommand, JobEvent, JobKind

    jobs = client.app.state.container.jobs
    assert jobs is not None

    async def seed() -> str:
        job = await jobs.enqueue(
            JobCommand(kind=JobKind.IMPORT, payload={"kind": "import"}), "live-sse"
        )
        await jobs.append_event(
            job.job_id, JobEvent(job_id=job.job_id, seq=1, event="job.progress", progress=0.1)
        )
        return job.job_id

    job_id = asyncio.run(seed())

    async def late() -> None:
        await asyncio.sleep(0.2)
        await jobs.append_event(
            job_id, JobEvent(job_id=job_id, seq=2, event="job.progress", progress=0.5)
        )
        await jobs.append_event(
            job_id, JobEvent(job_id=job_id, seq=3, event="job.completed", progress=1.0)
        )
        from qa_contracts.operations import JobState

        current = await jobs.get(job_id)
        await jobs.update(
            current.model_copy(update={"state": JobState.SUCCEEDED, "progress": 1.0}),
            current.revision,
        )

    async def drive() -> str:
        from qa_service.routes import operations

        original = operations.JOB_SSE_POLL_SECONDS
        operations.JOB_SSE_POLL_SECONDS = 0
        task = asyncio.create_task(late())
        try:
            streamed = []
            async for name in _consume(client, job_id):
                streamed.append(name)
            await task
            return streamed
        finally:
            operations.JOB_SSE_POLL_SECONDS = original

    names = asyncio.run(drive())
    assert names.count("job.progress") == 2, names
    assert names[-1] == "job.completed", names


async def _consume(client: TestClient, job_id: str):
    """Run the route's live generator directly; TestClient buffers a stream."""
    from qa_service.routes import operations

    jobs = client.app.state.container.jobs
    async for event in operations._live_events(jobs, job_id, 0):
        if event is None:
            continue
        yield event.event


# -- finding 5: acceptance captures session revisions in-transaction --------


def test_accept_rejects_a_session_revision_that_moved_under_it(tmp_path: Path) -> None:
    from qa_contracts.answers import Session, SubmitAnswer
    from qa_contracts.models import EffectiveInference, InferenceSelection
    from qa_contracts.selection import AutoSelection, HistoryPolicy
    from qa_infrastructure.repositories import SQLiteConversationRepository

    async def scenario() -> None:
        database = tmp_path / "var" / "race.sqlite3"
        creator = SQLiteStore(database)
        await creator.migrate("head")
        await creator.close()
        store = SQLiteStore(database)
        await store.open()
        try:
            repository = SQLiteConversationRepository(store)
            await repository.create_session(
                Session(
                    session_id="s1",
                    principal_id="p",
                    selection=AutoSelection(),
                    scope_revision=1,
                    history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
                    inference=InferenceSelection(),
                    inference_revision=1,
                )
            )
            await repository.update_selection(
                "s1", AutoSelection(max_kbs=2), HistoryPolicy.RESET_ON_SCOPE_CHANGE, 1
            )
            with pytest.raises(Conflict):
                await repository.accept_answer(
                    "s1",
                    SubmitAnswer(question="q"),
                    AutoSelection(),
                    1,  # stale: the PATCH above moved it to 2
                    EffectiveInference(selection=InferenceSelection(), source="request"),
                    1,
                    "",
                    "",
                )
        finally:
            await store.close()

    asyncio.run(scenario())


# -- finding 6: an idempotency key cannot cross sessions ---------------------


def test_answer_idempotency_key_is_scoped_to_its_session(api) -> None:
    client, transport = api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    kb = _kb(client)
    _document(client, kb["kb_id"])
    profile = client.post(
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
    ).json()
    inference = {"profile_id": profile["profile_id"], "policy": "local_only"}

    sessions = [
        client.post("/v1/sessions", json={"inference": inference}).json()["session_id"]
        for _ in range(2)
    ]
    transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
        {"response": "", "done": True}
    ]
    transport.post_responses["http://127.0.0.1:11434/api/embed"] = {
        "embeddings": [[1.0]]
    }
    body = {"question": "安装步骤", "inference": inference}
    first = client.post(
        f"/v1/sessions/{sessions[0]}/answers",
        json=body,
        headers={"Idempotency-Key": "cross-session"},
    )
    assert first.status_code == 202, first.text
    second = client.post(
        f"/v1/sessions/{sessions[1]}/answers",
        json=body,
        headers={"Idempotency-Key": "cross-session"},
    )
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "CONFLICT"


# -- finding 10: content and imports publish by default ---------------------


def test_content_edits_publish_unless_explicitly_staged(api) -> None:
    """§3.2.1: an ordinary edit is searchable; only ``stage`` stays a draft."""
    client, _transport = api
    kb = _kb(client)
    first = _document(client, kb["kb_id"], "第一版正文。")
    assert first["requires_publish"] is False
    active = client.get(f"/v1/kbs/{kb['kb_id']}").json()["active_version_id"]
    assert active == first["version_id"], "a normal edit must activate its snapshot"

    staged = client.post(
        f"/v1/kbs/{kb['kb_id']}/documents",
        json={
            "kb_id": kb["kb_id"],
            "title": "草稿",
            "text": "仅供暂存的正文。",
            "stage": True,
        },
    )
    assert staged.status_code == 202, staged.text
    assert staged.json()["requires_publish"] is True
    assert (
        client.get(f"/v1/versions/{staged.json()['version_id']}").json()["state"]
        == "ready"
    )
    assert (
        client.get(f"/v1/kbs/{kb['kb_id']}").json()["active_version_id"]
        == first["version_id"]
    ), "a staged edit must not move the active pointer"


def test_worker_import_publishes_by_default_and_honours_stage(tmp_path: Path) -> None:
    """§3.2.1: a confirmed import activates its snapshot unless staged."""
    client, kb_id = _import_client(tmp_path)
    try:
        _exercise_import_publish(client, kb_id)
    finally:
        client.__exit__(None, None, None)


def _exercise_import_publish(client: TestClient, kb_id: str) -> None:
    import hashlib

    class _Upload:
        def __init__(self, api: TestClient) -> None:
            self.api = api

        def __call__(self, text: str) -> None:
            payload = text.encode("utf-8")
            batch = self.api.post(
                "/v1/uploads",
                json={
                    "source_id": "src_publish",
                    "files": [{
                        "relative_path": "a.md",
                        "digest": hashlib.sha256(payload).hexdigest(),
                        "size": len(payload),
                    }],
                },
            ).json()
            put = self.api.put(
                f"/v1/uploads/{batch['batch_id']}/files",
                params={"relative_path": "a.md"},
                content=payload,
            )
            assert put.status_code == 202, put.text
            done = self.api.post(f"/v1/uploads/{batch['batch_id']}/complete")
            assert done.status_code == 202, done.text

    upload = _Upload(client)
    upload("# A\n\nfirst\n")

    def submit(stage: bool) -> dict:
        body = {"kb_id": kb_id, "source_id": "src_publish", "mode": "merge"}
        preview = client.post(f"/v1/kbs/{kb_id}/imports/preview", json=body)
        assert preview.status_code == 202, preview.text
        applied = client.post(
            f"/v1/kbs/{kb_id}/imports",
            json={
                **body,
                "expected_preview_hash": preview.json()["preview_hash"],
                "stage": stage,
            },
        )
        assert applied.status_code == 202, applied.text
        from qa_service.worker import run_once

        asyncio.run(run_once(client.app.state.container))
        return client.get(f"/v1/jobs/{applied.json()['job_id']}").json()

    normal = submit(stage=False)
    assert normal["state"] == "succeeded", normal
    assert (
        client.get(f"/v1/kbs/{kb_id}").json()["active_version_id"]
        == normal["result_version_id"]
    ), "a confirmed import becomes active without a second manual step"

    upload("# B\n\nsecond\n")
    staged = submit(stage=True)
    assert staged["state"] == "succeeded", staged
    assert (
        client.get(f"/v1/versions/{staged['result_version_id']}").json()["state"]
        == "ready"
    ), "a staged import stays READY"
    assert (
        client.get(f"/v1/kbs/{kb_id}").json()["active_version_id"]
        == normal["result_version_id"]
    ), "a staged import must not move the active pointer"


# -- finding 11: concurrent confirms start one transfer ---------------------


def test_two_confirms_for_the_same_target_queue_one_install(api) -> None:
    client, transport = api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {"models": []}
    transport.post_responses["http://127.0.0.1:11434/api/show"] = {
        "details": {"family": "bert"},
        "license": "MIT",
    }
    previews = [
        client.post(
            "/v1/model-installs/preview",
            json={"target_id": "ollama-local", "model_ref": "bge-m3:latest"},
        ).json()
        for _ in range(2)
    ]
    jobs = []
    for index, preview in enumerate(previews):
        response = client.post(
            "/v1/model-installs",
            json={
                "preview_id": preview["preview_id"],
                "preview_hash": preview["preview_hash"],
                "confirmed": True,
            },
            headers={"Idempotency-Key": f"parallel-{index}"},
        )
        assert response.status_code == 202, response.text
        jobs.append(response.json()["job_id"])
    assert jobs[0] == jobs[1], "one target/model may have only one active transfer"

    # A finished job must not block a later legitimate reinstall.
    from qa_contracts.operations import JobState

    container = client.app.state.container
    stored = asyncio.run(container.jobs.get(jobs[0]))
    asyncio.run(
        container.jobs.update(
            stored.model_copy(update={"state": JobState.CANCELLED}), stored.revision
        )
    )
    third = client.post(
        "/v1/model-installs",
        json={
            "preview_id": previews[1]["preview_id"],
            "preview_hash": previews[1]["preview_hash"],
            "confirmed": True,
        },
        headers={"Idempotency-Key": "parallel-2"},
    )
    assert third.status_code == 202, third.text
    assert third.json()["job_id"] != jobs[0]
