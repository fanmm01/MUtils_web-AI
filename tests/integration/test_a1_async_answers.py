"""A1 asynchronous answers: live SSE, cancellation and unknown model-call audit.

The generation transport is a fake whose stream blocks on an event, so the test
proves the SSE route pushes persisted deltas *while generation is still running*
instead of replaying a finished answer.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import ChunkingSettings, Settings

_DIGEST = "sha256:" + "a" * 64


class GatedTransport:
    """Fake Ollama transport; generation waits until the test releases it."""

    def __init__(self) -> None:
        self.get_responses: dict[str, Mapping[str, Any]] = {}
        self.stream_started = threading.Event()
        self.release_first = threading.Event()
        self.release_second = threading.Event()
        self.stream_calls: list[tuple[str, dict[str, Any]]] = []
        self.citation_ids: list[str] = []
        self.fail_generate = False

    async def get(self, url: str) -> Mapping[str, Any]:
        if url not in self.get_responses:
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("unrecorded fake request")
        return self.get_responses[url]

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        if url.endswith("/api/embed"):
            return {"embeddings": [[1.0]]}
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable("unrecorded fake request")

    async def _stream(self, url: str, body: Mapping[str, Any]):
        self.stream_calls.append((url, dict(body)))
        self.stream_started.set()
        if self.fail_generate:
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("runtime generation failed")
        while not self.release_first.is_set():
            await asyncio.sleep(0.01)
        yield {
            "response": json.dumps(
                {"text": "运行安装程序。", "citation_ids": self.citation_ids},
                ensure_ascii=False,
            )
            + "\n"
        }
        while not self.release_second.is_set():
            await asyncio.sleep(0.01)
        yield {"response": "", "done": True}

    def stream_json(
        self, url: str, body: Mapping[str, Any]
    ) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


@pytest.fixture()
def async_answer(tmp_path: Path):
    database = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(database).migrate("head"))
    settings = Settings(
        mode="operational",
        organized_answers=False,  # Legacy JSONL transport exercises the pre-selector protocol.
        data_dir=tmp_path / "var",
        runtime_targets=[
            {"target_id": "ollama-local", "kind": "ollama", "display_name": "local"}
        ],
        runtime_endpoints={"ollama-local": "http://127.0.0.1:11434"},
        chunking=ChunkingSettings(target_tokens=120, overlap_tokens=20),
    )
    app = create_app(settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        from qa_service.models import build_model_runtime

        services = build_model_runtime(app.state.container)
        assert services is not None
        transport = GatedTransport()
        services.swap_transport(transport)
        transport.get_responses["http://127.0.0.1:11434/api/version"] = {
            "version": "0.17.5"
        }
        transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
            "models": [{"name": "qwen3:8b", "digest": _DIGEST}]
        }
        client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
        kb = client.post("/v1/kbs", json={"name": "产品", "description": "安装"}).json()
        client.post(
            f"/v1/kbs/{kb['kb_id']}/documents",
            json={"kb_id": kb["kb_id"], "title": "安装", "text": "安装步骤：运行安装程序。"},
        )
        versions = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()
        # The document edit published directly (§3.2.1); the CAS replay is a no-op.
        client.post(
            f"/v1/versions/{versions[-1]['version_id']}/publish",
            json={"expected_active_version_id": versions[-1]["version_id"]},
        )
        chunk_id = client.post(
            "/v1/search", json={"question": "安装步骤", "top_k": 5}
        ).json()["hits"][0]["chunk_id"]
        transport.citation_ids = [chunk_id]
        profile = client.post(
            "/v1/inference-profiles",
            json={
                "roles": {
                    role: {
                        "model_id": "ollama-local:qwen3:8b",
                        "exact_tag": "qwen3:8b",
                        "digest": _DIGEST,
                        "identity_status": "resolved",
                        "runtime_target_id": "ollama-local",
                    }
                    for role in ("generator", "support_checker", "token_counter")
                },
                "policy_default": "local_only",
            },
        ).json()
        yield client, transport, profile, chunk_id
        # Never leave a background stream blocked after a failed assertion.
        transport.release_first.set()
        transport.release_second.set()


def _session(client: TestClient, profile_id: str) -> str:
    created = client.post(
        "/v1/sessions",
        json={"inference": {"profile_id": profile_id, "policy": "local_only"}},
    )
    assert created.status_code == 201, created.text
    return created.json()["session_id"]


def _wait_terminal(client: TestClient, answer_id: str) -> dict:
    """Return the terminal row and wait until its background task released the store.

    Reading the repository with ``asyncio.run`` from the test thread while the
    app's background task still holds the shared SQLite lock binds that lock to
    another event loop, which is a test-harness race, not an API behaviour.
    """
    current: dict = {}
    for _ in range(500):
        current = client.get(f"/v1/answers/{answer_id}").json()
        if current["status"] != "pending":
            break
        threading.Event().wait(0.02)
    tasks = client.app.state.container.answer_tasks
    for _ in range(500):
        if answer_id not in tasks:
            break
        threading.Event().wait(0.01)
    return current


def _submit(client: TestClient, session_id: str, key: str) -> dict:
    response = client.post(
        f"/v1/sessions/{session_id}/answers",
        json={"question": "安装步骤"},
        headers={"Idempotency-Key": key},
    )
    assert response.status_code == 202, response.text
    return response.json()["answer"]


def test_async_answer_returns_pending_and_sse_streams_live(async_answer) -> None:
    client, transport, profile, _chunk_id = async_answer
    session_id = _session(client, profile["profile_id"])
    answer = _submit(client, session_id, "live-1")
    assert answer["status"] == "pending"
    assert transport.stream_started.wait(timeout=5)

    # Generation is still blocked in the first fragment: the SSE response must
    # still deliver the events persisted so far, then continue live.
    buffered: list[str] = []

    def read_stream() -> None:
        with client.stream(
            "GET",
            f"/v1/answers/{answer['answer_id']}/events",
            headers={"Accept": "text/event-stream", "Last-Event-ID": "0"},
        ) as response:
            for line in response.iter_lines():
                if line.startswith("event: "):
                    buffered.append(line)
                if "answer.completed" in line:
                    return

    reader = threading.Thread(target=read_stream, daemon=True)
    reader.start()
    # Wait until at least the acceptance/binding events have been delivered.
    for _ in range(200):
        if any("answer.accepted" in item for item in buffered):
            break
        threading.Event().wait(0.01)
    assert any("answer.accepted" in item for item in buffered)
    assert not any("answer.completed" in item for item in buffered)

    transport.release_first.set()
    transport.release_second.set()
    reader.join(timeout=10)
    if reader.is_alive():
        replay_debug = client.get(f"/v1/answers/{answer['answer_id']}/events").json()
        raise AssertionError(
            f"SSE reader did not finish; buffered={buffered}; events={replay_debug}"
        )
    assert any("answer.delta" in item for item in buffered)
    assert any("answer.completed" in item for item in buffered)

    final = client.get(f"/v1/answers/{answer['answer_id']}").json()
    assert final["status"] == "completed", final
    replay = client.get(f"/v1/answers/{answer['answer_id']}/events").json()
    assert [item["event"] for item in replay][0] == "answer.accepted"
    assert replay[-1]["event"] == "answer.completed"
    assert [item["id"] for item in replay] == list(range(1, len(replay) + 1))


def test_cancel_pending_answer_marks_unknown_and_keeps_terminal_event(async_answer) -> None:
    client, transport, profile, _chunk_id = async_answer
    session_id = _session(client, profile["profile_id"])
    answer = _submit(client, session_id, "cancel-1")
    assert transport.stream_started.wait(timeout=5)

    cancelled = client.post(f"/v1/answers/{answer['answer_id']}/cancel")
    assert cancelled.status_code == 200, cancelled.text

    transport.release_first.set()
    transport.release_second.set()
    events: list[dict] = []
    for _ in range(500):
        events = client.get(f"/v1/answers/{answer['answer_id']}/events").json()
        if events and events[-1]["event"] in {
            "answer.cancelled", "answer.failed", "answer.completed"
        }:
            break
        threading.Event().wait(0.02)
    assert events and events[-1]["event"] in {"answer.cancelled", "answer.failed"}

    store = client.app.state.container.store
    rows = asyncio.run(
        store.fetchall(
            "SELECT state FROM model_calls WHERE owner_id = ?",
            (answer["answer_id"],),
        )
    )
    # A cancelled in-flight call has unknown usage; never record it as ok.
    assert [row["state"] for row in rows] == ["unknown"]


def test_async_answer_idempotency_key_replays_the_same_answer(async_answer) -> None:
    client, transport, profile, _chunk_id = async_answer
    session_id = _session(client, profile["profile_id"])
    first = _submit(client, session_id, "idem-1")
    assert transport.stream_started.wait(timeout=5)
    replay = _submit(client, session_id, "idem-1")
    assert replay["answer_id"] == first["answer_id"]
    transport.release_first.set()
    transport.release_second.set()


def test_sse_json_and_stream_share_the_same_persisted_events(async_answer) -> None:
    client, transport, profile, _chunk_id = async_answer
    session_id = _session(client, profile["profile_id"])
    answer = _submit(client, session_id, "parity-1")
    assert transport.stream_started.wait(timeout=5)
    transport.release_first.set()
    transport.release_second.set()
    for _ in range(500):
        current = client.get(f"/v1/answers/{answer['answer_id']}").json()
        if current["status"] != "pending":
            break
        threading.Event().wait(0.02)
    replay = client.get(f"/v1/answers/{answer['answer_id']}/events").json()
    streamed = client.get(
        f"/v1/answers/{answer['answer_id']}/events",
        headers={"Accept": "text/event-stream"},
    ).text
    for item in replay:
        payload = json.loads(
            next(
                line.removeprefix("data: ")
                for line in streamed.splitlines()
                if line.startswith("data: ") and f'"seq":{item["id"]}' in line
            )
        )
        assert payload == item["data"]


def test_citation_detail_stays_pinned_and_requires_access(async_answer) -> None:
    """A historical citation keeps its revision after publish; access is rechecked."""
    from qa_contracts.models import AccessScope
    from qa_contracts.operations import Principal
    from qa_service.deps import get_principal, scaffold_scope

    client, transport, profile, _chunk_id = async_answer
    session_id = _session(client, profile["profile_id"])
    answer = _submit(client, session_id, "citation-pin")
    assert transport.stream_started.wait(timeout=5)
    transport.release_first.set()
    transport.release_second.set()
    for _ in range(500):
        current = client.get(f"/v1/answers/{answer['answer_id']}").json()
        if current["status"] != "pending":
            break
        threading.Event().wait(0.02)
    assert current["status"] == "completed", current
    citation = current["citations"][0]
    original_revision = citation["revision_id"]
    first = client.get(
        f"/v1/answers/{answer['answer_id']}/citations/{citation['citation_id']}"
    )
    assert first.status_code == 200, first.text
    detail = first.json()
    assert detail["citation"]["revision_id"] == original_revision
    assert detail["citation"]["version_id"] == citation["version_id"]

    # Supplement the base and publish; the old citation detail must not move.
    client.post(
        f"/v1/kbs/{citation['kb_id']}/documents",
        json={"kb_id": citation["kb_id"], "title": "补库", "text": "新增正文。"},
    )
    versions = client.get(f"/v1/kbs/{citation['kb_id']}/versions").json()
    newer = versions[-1]["version_id"]
    # §3.2.1: the supplement published itself, so the active pointer is already
    # the new version; replay the CAS against it as an idempotent no-op.
    published = client.post(
        f"/v1/versions/{newer}/publish",
        json={"expected_active_version_id": newer},
    )
    assert published.status_code == 200, published.text
    assert published.json()["version_id"] == newer
    again = client.get(
        f"/v1/answers/{answer['answer_id']}/citations/{citation['citation_id']}"
    )
    assert again.status_code == 200, again.text
    assert again.json() == detail

    # A different principal cannot read the answer or its citation detail.
    app = client.app
    app.dependency_overrides[get_principal] = lambda: Principal(principal_id="viewer")
    try:
        denied_owner = client.get(
            f"/v1/answers/{answer['answer_id']}/citations/{citation['citation_id']}"
        )
    finally:
        app.dependency_overrides.clear()
    assert denied_owner.status_code == 403, denied_owner.text

    # Revoking the KB from the server-derived scope denies the pinned revision.
    app.dependency_overrides[scaffold_scope] = lambda: AccessScope(
        principal_id="local-operator", kb_ids=[]
    )
    try:
        denied_scope = client.get(
            f"/v1/answers/{answer['answer_id']}/citations/{citation['citation_id']}"
        )
    finally:
        app.dependency_overrides.clear()
    assert denied_scope.status_code == 403, denied_scope.text


def test_no_match_answer_persists_a_terminal_refused_event(async_answer) -> None:
    """A selection refusal must end the SSE stream, not leave it hanging."""
    client, _transport, profile, _chunk_id = async_answer
    session_id = _session(client, profile["profile_id"])
    response = client.post(
        f"/v1/sessions/{session_id}/answers",
        json={"question": "completely unrelated question", "selection": {"mode": "auto"}},
        headers={"Idempotency-Key": "no-match"},
    )
    assert response.status_code == 202, response.text
    answer = response.json()["answer"]
    for _ in range(200):
        current = client.get(f"/v1/answers/{answer['answer_id']}").json()
        if current["status"] != "pending":
            break
        threading.Event().wait(0.02)
    assert current["status"] == "refused", current
    events = client.get(f"/v1/answers/{answer['answer_id']}/events").json()
    assert events and events[-1]["event"] == "answer.refused", events
    assert events[-1]["data"]["data"]["reason"] == current["refusal_reason"]
    streamed = client.get(
        f"/v1/answers/{answer['answer_id']}/events",
        headers={"Accept": "text/event-stream"},
    ).text
    assert "event: answer.refused" in streamed


def test_execution_failure_ends_the_answer_and_its_stream(async_answer) -> None:
    """A provider failure inside execute() must not leave the answer pending."""
    client, transport, profile, _chunk_id = async_answer
    session_id = _session(client, profile["profile_id"])
    transport.fail_generate = True
    answer = _submit(client, session_id, "fail-1")
    for _ in range(300):
        current = client.get(f"/v1/answers/{answer['answer_id']}").json()
        if current["status"] != "pending":
            break
        threading.Event().wait(0.02)
    assert current["status"] == "failed", current
    # The persisted event carries the frozen generic reason; the row records the
    # failure without pretending the provider succeeded.
    assert current["error_code"] == "answer_execution_failed", current
    events = client.get(f"/v1/answers/{answer['answer_id']}/events").json()
    assert events[-1]["event"] == "answer.failed", events
    assert events[-1]["data"]["data"]["reason"] == "answer_execution_failed"


def test_second_turn_loads_the_first_turn_as_pinned_history(async_answer) -> None:
    """Persisted Turn rows must become PinnedTurn history for the next answer."""
    import asyncio

    client, transport, profile, _chunk_id = async_answer
    session_id = _session(client, profile["profile_id"])
    first = _submit(client, session_id, "history-1")
    transport.release_first.set()
    transport.release_second.set()
    current = _wait_terminal(client, first["answer_id"])
    assert current["status"] == "completed", current

    repository = client.app.state.container.conversations
    turns = asyncio.run(repository.list_turns(session_id))
    assert len(turns) == 1
    pinned = turns[0]
    # The row must carry enough to reconstruct the generation-time history; a
    # plain Turn here is exactly the defect this test guards against.
    assert hasattr(pinned, "segment_id"), pinned
    assert hasattr(pinned, "resolved_scope") and pinned.resolved_scope is not None
    assert hasattr(pinned, "effective_inference")
    assert pinned.scope_revision == 1 and pinned.inference_revision == 1

    # A second answer in the same scope must land in the same stable segment.
    transport.stream_started.clear()
    transport.release_first.clear()
    second = _submit(client, session_id, "history-2")
    assert transport.stream_started.wait(timeout=5)
    transport.release_first.set()
    current = _wait_terminal(client, second["answer_id"])
    assert current["status"] == "completed", current
    turns = asyncio.run(repository.list_turns(session_id))
    assert [turn.segment_id for turn in turns] == [pinned.segment_id] * 2


def test_scope_segment_id_is_stable_across_prepared_selections(async_answer) -> None:
    """The random prepared-selection id must not be used as a history segment."""
    from qa_contracts.selection import PinnedKBTarget, ResolvedScope
    from qa_service.conversations import _segment_id

    first = ResolvedScope(
        scope_id="prepared-1", targets=[PinnedKBTarget(kb_id="kb", version_id="v1")]
    )
    second = ResolvedScope(
        scope_id="prepared-2", targets=[PinnedKBTarget(kb_id="kb", version_id="v1")]
    )
    other = ResolvedScope(
        scope_id="prepared-3", targets=[PinnedKBTarget(kb_id="kb", version_id="v2")]
    )
    assert _segment_id(first) == _segment_id(second)
    assert _segment_id(first) != _segment_id(other)


def test_ask_returns_a_handle_when_wait_seconds_expires(async_answer) -> None:
    """``wait_seconds`` is a bound: an unfinished answer yields a pollable handle."""
    client, transport, profile, _chunk_id = async_answer
    transport.release_first.clear()
    transport.release_second.clear()
    response = client.post(
        "/v1/ask",
        json={
            "question": "安装步骤",
            "wait_seconds": 0.2,
            "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
        },
        headers={"Idempotency-Key": "ask-handle"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["answer"] is None
    handle = body["handle"]
    assert handle["status"] == "pending"
    assert handle["poll_url"] == f"/v1/answers/{handle['answer_id']}"
    assert handle["events_url"].endswith("/events")
    transport.release_first.set()
    transport.release_second.set()
    for _ in range(300):
        current = client.get(handle["poll_url"]).json()
        if current["status"] != "pending":
            break
        threading.Event().wait(0.02)
    assert current["status"] == "completed", current
