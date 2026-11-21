"""A1 answer-route and conversation-execution edges over the real ASGI app."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qa_assistant.service import QAService
from qa_contracts.errors import ProviderUnavailable, TransientProviderError
from qa_contracts.models import (
    AccessScope,
    InferencePolicy,
    InferenceSelection,
)
from qa_contracts.operations import Principal
from qa_contracts.selection import AutoSelection
from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.conversations import ConversationService
from qa_service.settings import ChunkingSettings, Settings

_DIGEST = "sha256:" + "b" * 64


class ScriptedTransport:
    """One scripted generation response; no network, no blocking by default."""

    def __init__(self) -> None:
        self.answer_text = "运行安装程序。"
        self.citation_ids: list[str] = []
        self.fail = False
        self.calls = 0

    async def get(self, url: str) -> Mapping[str, Any]:
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable("unrecorded fake request")

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        if url.endswith("/api/embed"):
            return {"embeddings": [[1.0]]}
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable("unrecorded fake request")

    async def _stream(self, url: str, body: Mapping[str, Any]):
        self.calls += 1
        if self.fail:
            raise ProviderUnavailable("runtime generation failed")
        yield {
            "response": json.dumps(
                {"text": self.answer_text, "citation_ids": self.citation_ids},
                ensure_ascii=False,
            )
            + "\n"
        }
        yield {"response": "", "done": True}

    def stream_json(self, url: str, body: Mapping[str, Any]) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


@pytest.fixture()
def answer_api(tmp_path: Path):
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

        model_service = build_model_runtime(app.state.container)
        assert model_service is not None
        transport = ScriptedTransport()
        model_service.swap_transport(transport)
        kb = client.post("/v1/kbs", json={"name": "产品", "description": "安装"}).json()
        client.post(
            f"/v1/kbs/{kb['kb_id']}/documents",
            json={"kb_id": kb["kb_id"], "title": "安装", "text": "安装步骤：运行安装程序。"},
        )
        version = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()[-1]
        client.post(
            f"/v1/versions/{version['version_id']}/publish",
            json={"expected_active_version_id": None},
        )
        chunk_id = client.post("/v1/search", json={"question": "安装步骤"}).json()["hits"][0][
            "chunk_id"
        ]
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
        yield client, transport, profile, version


def _inference(profile: dict) -> dict:
    return {"profile_id": profile["profile_id"], "policy": "local_only"}


def _wait_terminal(client: TestClient, answer_id: str) -> dict:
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


def test_ask_reuses_an_existing_session_and_replays_idempotently(answer_api) -> None:
    client, _transport, profile, _version = answer_api
    session = client.post(
        "/v1/sessions", json={"inference": _inference(profile)}
    ).json()
    first = client.post(
        "/v1/ask",
        json={
            "session_id": session["session_id"],
            "question": "安装步骤",
            "inference": _inference(profile),
            "wait_seconds": 20,
        },
        headers={"Idempotency-Key": "ask-session"},
    )
    assert first.status_code == 200, first.text
    body = first.json()
    answer = body.get("answer")
    assert answer is not None and answer["session_id"] == session["session_id"]
    replay = client.post(
        "/v1/ask",
        json={
            "session_id": session["session_id"],
            "question": "安装步骤",
            "inference": _inference(profile),
            "wait_seconds": 20,
        },
        headers={"Idempotency-Key": "ask-session"},
    )
    assert replay.status_code == 200
    assert replay.json()["answer"]["answer_id"] == answer["answer_id"]


def test_submitting_an_already_terminal_idempotent_answer_does_not_regenerate(answer_api) -> None:
    client, transport, profile, _version = answer_api
    session = client.post("/v1/sessions", json={"inference": _inference(profile)}).json()
    submitted = client.post(
        f"/v1/sessions/{session['session_id']}/answers",
        json={"question": "安装步骤"},
        headers={"Idempotency-Key": "terminal-replay"},
    )
    assert submitted.status_code == 202, submitted.text
    answer_id = submitted.json()["answer"]["answer_id"]
    _wait_terminal(client, answer_id)
    calls = transport.calls
    replay = client.post(
        f"/v1/sessions/{session['session_id']}/answers",
        json={"question": "安装步骤"},
        headers={"Idempotency-Key": "terminal-replay"},
    )
    assert replay.status_code == 202
    assert replay.json()["answer"]["status"] != "pending"
    assert transport.calls == calls


@pytest.mark.parametrize("recover", [True, False])
def test_answer_retries_only_transient_retrieval_on_the_prepared_scope(
    answer_api, monkeypatch, recover,
) -> None:
    client, transport, profile, _version = answer_api
    original = QAService.select_and_retrieve
    attempts = []

    async def fail_then_retrieve(self, query, prepared, context, binding, access, **kwargs):
        attempts.append((prepared, binding, access))
        if len(attempts) < 3 or not recover:
            raise TransientProviderError("test retrieval outage")
        return await original(self, query, prepared, context, binding, access, **kwargs)

    async def local_catalog(url):
        assert url.endswith("/api/tags")
        return {"models": [{"name": "qwen3:8b", "digest": _DIGEST}]}

    monkeypatch.setattr("qa_assistant.calls._RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(QAService, "select_and_retrieve", fail_then_retrieve)
    monkeypatch.setattr(transport, "get", local_catalog)
    submitted = client.post("/v1/ask", json={
        "question": "安装步骤", "inference": _inference(profile), "wait_seconds": 10,
    }).json()["answer"]
    assert len(attempts) == 3 and all(item == attempts[0] for item in attempts)
    assert submitted["status"] == ("completed" if recover else "failed")
    if not recover:
        assert not transport.calls and not submitted["text"]
        assert submitted["error_code"] == "PROVIDER_UNAVAILABLE"
        with client.stream(
            "GET", f"/v1/answers/{submitted['answer_id']}/events",
            headers={"Accept": "text/event-stream"},
        ) as stream:
            replay = "\n".join(stream.iter_lines())
        assert replay.count("event: answer.failed") == 1, replay
        assert "PROVIDER_UNAVAILABLE" in replay and "test retrieval outage" not in replay


def test_bad_last_event_id_and_unknown_answer_are_errors(answer_api) -> None:
    client, _transport, profile, _version = answer_api
    session = client.post("/v1/sessions", json={"inference": _inference(profile)}).json()
    submitted = client.post(
        f"/v1/sessions/{session['session_id']}/answers",
        json={"question": "安装步骤"},
    ).json()["answer"]
    _wait_terminal(client, submitted["answer_id"])
    bad = client.get(
        f"/v1/answers/{submitted['answer_id']}/events",
        headers={"Last-Event-ID": "not-an-int"},
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "VALIDATION_FAILED"
    missing = client.get("/v1/answers/missing/events")
    assert missing.status_code == 404
    assert client.get("/v1/answers/missing").status_code == 404


def test_events_cursor_replays_only_the_tail(answer_api) -> None:
    client, _transport, profile, _version = answer_api
    session = client.post("/v1/sessions", json={"inference": _inference(profile)}).json()
    submitted = client.post(
        f"/v1/sessions/{session['session_id']}/answers",
        json={"question": "安装步骤"},
    ).json()["answer"]
    _wait_terminal(client, submitted["answer_id"])
    events = client.get(f"/v1/answers/{submitted['answer_id']}/events").json()
    assert events
    tail = client.get(
        f"/v1/answers/{submitted['answer_id']}/events",
        headers={"Last-Event-ID": str(events[-2]["id"])},
    ).json()
    assert [item["id"] for item in tail] == [events[-1]["id"]]
    empty = client.get(
        f"/v1/answers/{submitted['answer_id']}/events",
        headers={"Last-Event-ID": str(events[-1]["id"])},
    ).json()
    assert empty == []


def test_execute_requires_a_qa_service_and_records_pre_loop_failures() -> None:
    """A pre-loop failure is a durable ``failed`` row, not a raised exception.

    Nothing retries a pending answer, so surfacing the error only to the caller
    left SSE clients hanging forever (F1/G11).
    """
    from qa_contracts.answers import Answer

    class Repository:
        def __init__(self) -> None:
            self.answer = Answer(answer_id="a1", session_id="s", question="q")
            self.finalized: list[object] = []
            self.events: list[object] = []

        async def get_answer(self, answer_id):
            return self.answer

        async def answer_execution(self, answer_id):
            return {
                "binding_id": None,
                "access": None,
                "scope_revision": 1,
                "inference_revision": 1,
            }

        async def finalize_answer(self, answer_id, result, expected):
            self.answer = result
            self.finalized.append(result)
            return result

        async def finalize_answer_with_event(
            self, answer_id, result, expected, event, **kwargs
        ):
            self.answer = result
            self.finalized.append(result)
            self.events.append(event)
            return result

        async def append_event(self, answer_id, event):
            self.events.append(event)

        async def read_events(self, answer_id, after, limit):
            return [event for event in self.events if event.seq > after][:limit]

    repository = Repository()
    service = ConversationService(repository=repository, qa_service=object())
    result = asyncio.run(service.execute("a1"))
    assert result.status.value == "failed"
    assert [event.event for event in repository.events] == ["answer.failed"]

    class Repository3(Repository):
        async def answer_execution(self, answer_id):
            return {
                "binding_id": "b",
                "access": None,
                "scope_revision": 1,
                "inference_revision": 1,
            }

    class Models:
        def __init__(self) -> None:
            self._repository = self

        async def get_binding(self, binding_id):
            from qa_contracts.models import InferenceBinding

            return InferenceBinding(binding_id="b", policy=InferencePolicy.LOCAL_ONLY)

    repository = Repository3()
    service = ConversationService(
        repository=repository, qa_service=object(), model_service=Models()
    )
    result = asyncio.run(service.execute("a1"))
    assert result.status.value == "failed"
    assert repository.finalized and repository.finalized[-1].status.value == "failed"


class _Repository:
    def __init__(self) -> None:
        from qa_contracts.answers import Answer, AnswerTerminal
        from qa_contracts.models import EffectiveInference

        self.answer = Answer(
            answer_id="a1",
            session_id="s",
            question="q",
            status=AnswerTerminal.PENDING,
            effective_inference=EffectiveInference(
                selection=InferenceSelection(
                    profile_id="p1", policy=InferencePolicy.LOCAL_ONLY
                ),
                profile_revision="r1",
                source="request",
            ),
            requested_selection=AutoSelection(),
        )
        self.finalized: list[str] = []
        self.finalized_results: list[object] = []
        self.events: list[object] = []
        self.segments: list[object] = []

    async def get_answer(self, answer_id):
        return self.answer

    async def get_session(self, session_id):
        from qa_contracts.answers import Session
        from qa_contracts.selection import AutoSelection, HistoryPolicy

        return Session(
            session_id=session_id,
            principal_id="p",
            selection=AutoSelection(),
            scope_revision=1,
            history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
            inference=InferenceSelection(),
            inference_revision=1,
        )

    async def answer_execution(self, answer_id):
        return {
            "binding_id": "b",
            "access": AccessScope(
                principal_id="p",
                kb_ids=["kb"],
                allowed_policies=[InferencePolicy.LOCAL_ONLY],
                allowed_profile_ids=["p1"],
            ),
            "scope_revision": 1,
            "inference_revision": 1,
        }

    async def list_turns(self, session_id):
        return []

    async def prior_answer_context(self, session_id, answer_id):
        return []

    async def set_answer_segment(self, answer_id, segment_id, scope, result):
        self.segments.append(segment_id)

    async def append_event(self, answer_id, event):
        self.events.append(event)

    async def read_events(self, answer_id, after, limit):
        return [event for event in self.events if event.seq > after][:limit]

    async def finalize_answer(self, answer_id, result, expected):
        self.finalized.append(result.status.value)
        self.finalized_results.append(result)
        return result

    async def finalize_answer_with_event(self, answer_id, result, expected, event, **kwargs):
        self.finalized.append(result.status.value)
        self.finalized_results.append(result)
        self.events.append(event)
        return result


class _Models:
    def __init__(self) -> None:
        self._repository = self

    async def get_binding(self, binding_id):
        from qa_contracts.models import InferenceBinding

        return InferenceBinding(binding_id="b", policy=InferencePolicy.LOCAL_ONLY)

    async def build_binding(self, profile_id, scopes):
        return await self.get_binding("b")


class _QA:
    def __init__(self, events: list[object] | None = None, error: Exception | None = None):
        self.events = events or []
        self.error = error

    async def prepare_selection(self, question, selection, context, access):
        return object()

    async def select_and_retrieve(self, question, prepared, context, binding, access, top_k):
        from qa_assistant.selection_retrieval import SelectedRetrieval
        from qa_contracts.selection import (
            PinnedKBTarget,
            ResolvedScope,
            SelectionResult,
            SelectionStatus,
        )

        scope = ResolvedScope(
            scope_id="scope", targets=[PinnedKBTarget(kb_id="kb", version_id="v1")]
        )
        return (
            SelectionResult(
                status=SelectionStatus.RESOLVED,
                mode="auto",
                targets=[PinnedKBTarget(kb_id="kb", version_id="v1")],
            ),
            SelectedRetrieval(question=question, scope=scope, binding_id="b", hits=[]),
        )

    async def answer_selected(
        self, generation, context, pinned, binding, selected, *, retrieval_question=None
    ):
        if self.error is not None:
            raise self.error
        for event in self.events:
            yield event


def _terminal_event(answer_id: str, kind: str = "answer.completed"):
    from qa_contracts.answers import (
        Answer,
        AnswerCancelledData,
        AnswerCancelledV2,
        AnswerCompletedData,
        AnswerCompletedV2,
        AnswerFailedData,
        AnswerFailedV2,
        AnswerRefusedData,
        AnswerRefusedV2,
    )

    common = dict(
        answer_id=answer_id,
        session_id="s",
        seq=1,
        scope_revision=1,
        inference_revision=1,
        binding_id="b",
        scope_id="scope",
    )
    if kind == "answer.completed":
        from qa_contracts.answers import AnswerTerminal
        from qa_contracts.models import InferenceBinding
        from qa_contracts.selection import PinnedKBTarget, ResolvedScope

        scope = ResolvedScope(
            scope_id="scope", targets=[PinnedKBTarget(kb_id="kb", version_id="v1")]
        )
        return AnswerCompletedV2(
            **common,
            data=AnswerCompletedData(
                answer=Answer(
                    answer_id=answer_id,
                    session_id="s",
                    question="q",
                    text="ok",
                    status=AnswerTerminal.COMPLETED,
                    resolved_scope=scope,
                    binding=InferenceBinding(
                        binding_id="b", policy=InferencePolicy.LOCAL_ONLY
                    ),
                )
            ),
        )
    if kind == "answer.refused":
        return AnswerRefusedV2(**common, data=AnswerRefusedData(reason="no_match"))
    if kind == "answer.cancelled":
        return AnswerCancelledV2(**common, data=AnswerCancelledData(reason="cancelled"))
    return AnswerFailedV2(**common, data=AnswerFailedData(reason="answer_execution_failed"))


@pytest.mark.parametrize(
    ("kind", "status"),
    [
        ("answer.completed", "completed"),
        ("answer.refused", "refused"),
        ("answer.cancelled", "cancelled"),
        ("answer.failed", "failed"),
    ],
)
def test_execute_maps_each_terminal_event_to_one_row(kind: str, status: str) -> None:
    repository = _Repository()
    service = ConversationService(
        repository=repository,
        qa_service=_QA(events=[_terminal_event("a1", kind)]),
        model_service=_Models(),
    )
    result = asyncio.run(service.execute("a1", Principal(principal_id="p")))
    assert result.status.value == status
    assert repository.finalized == [status]
    assert len([event for event in repository.events if event.event.startswith("answer.")]) == 1


@pytest.mark.parametrize(
    "kind", ["answer.refused", "answer.failed", "answer.cancelled"]
)
def test_a_terminal_without_a_payload_keeps_the_pinned_scope_and_binding(kind: str) -> None:
    """A refusal/failure/cancel must not rewrite the row with the pre-retrieval copy.

    Losing ``resolved_scope`` here makes a later issue resolution unable to prove
    that a supplemental revision belongs to the answer's KB, so it fails closed.
    """

    repository = _Repository()
    service = ConversationService(
        repository=repository,
        qa_service=_QA(events=[_terminal_event("a1", kind)]),
        model_service=_Models(),
    )
    result = asyncio.run(service.execute("a1", Principal(principal_id="p")))
    assert result.resolved_scope is not None
    assert result.resolved_scope.targets[0].kb_id == "kb"
    assert result.binding is not None and result.binding.binding_id == "b"
    stored = repository.finalized_results[-1]
    assert stored.resolved_scope is not None
    assert stored.binding is not None and stored.binding.binding_id == "b"


def test_execute_turns_a_broken_stream_into_one_failed_terminal() -> None:
    repository = _Repository()
    service = ConversationService(
        repository=repository,
        qa_service=_QA(error=RuntimeError("stream exploded")),
        model_service=_Models(),
    )
    result = asyncio.run(service.execute("a1", Principal(principal_id="p")))
    assert result.status.value == "failed"
    assert [event.event for event in repository.events] == ["answer.failed"]


def test_execute_returns_immediately_for_a_non_pending_answer() -> None:
    from qa_contracts.answers import Answer, AnswerTerminal

    class Repository(_Repository):
        def __init__(self) -> None:
            super().__init__()
            self.answer = Answer(
                answer_id="a1",
                session_id="s",
                question="q",
                status=AnswerTerminal.COMPLETED,
            )

    service = ConversationService(
        repository=Repository(), qa_service=_QA(), model_service=_Models()
    )
    result = asyncio.run(service.execute("a1"))
    assert result.status.value == "completed"


def test_cancel_of_a_task_that_never_started_persists_a_terminal_row() -> None:
    """F9: a scheduled-but-unstarted task must not leave the answer pending."""
    from qa_contracts.answers import Answer, AnswerTerminal

    class Repository(_Repository):
        def __init__(self) -> None:
            super().__init__()
            self.answer = Answer(answer_id="a1", session_id="s", question="q")
            self.cancel_called = False

        async def cancel_answer(self, answer_id, expected):
            self.cancel_called = True
            updated = self.answer.model_copy(update={"status": AnswerTerminal.CANCELLED})
            self.answer = updated
            return updated

    repository = Repository()
    tasks: dict[str, object] = {}

    class _UnstartedTask:
        def done(self) -> bool:
            return False

        def cancel(self) -> None:
            return None

        def __await__(self):
            async def noop():
                return None

            return noop().__await__()

    async def run() -> Answer:
        tasks["a1"] = _UnstartedTask()
        service = ConversationService(repository=repository, qa_service=None, tasks=tasks)
        return await service.cancel("a1", Principal(principal_id="p"))

    result = asyncio.run(run())
    assert result.status == AnswerTerminal.CANCELLED
    assert repository.cancel_called is True
    assert [event.event for event in repository.events] == ["answer.cancelled"]


def test_generator_format_failure_logs_shape_not_corpus(caplog, monkeypatch) -> None:
    """Default diagnostics describe the structure, never the model's sentences."""
    import logging

    from qa_assistant.generation import GeneratorFormatInvalid
    from qa_service.conversations import _log_generator_diagnostics

    monkeypatch.delenv("QA_GENERATOR_EXCERPT_LOG", raising=False)
    corpus_sentence = "运行安装程序并在完成后重启服务。"
    error = GeneratorFormatInvalid(
        "generator_format_invalid",
        '```json\n{"text": "' + corpus_sentence + '", "citation": "chunk_1"}\n```',
    )
    with caplog.at_level(logging.WARNING, logger="qa_service.answers"):
        _log_generator_diagnostics("answer_1", error, [])
    message = caplog.text
    assert "generator_format_invalid" in message and "answer_1" in message
    # The actionable structure: wrong key name and a fence.
    assert "'citation'" in message and "fenced=True" in message
    # The corpus sentence must not reach the log by default.
    assert corpus_sentence not in message
    assert "excerpt" not in message


def test_old_excerpt_flag_cannot_bypass_debug_payload_policy(caplog, monkeypatch) -> None:
    """Old environments cannot leak raw output into ordinary logs."""
    import logging

    from qa_assistant.generation import GeneratorFormatInvalid
    from qa_service.conversations import _log_generator_diagnostics

    monkeypatch.setenv("QA_GENERATOR_EXCERPT_LOG", "1")
    error = GeneratorFormatInvalid("generator_format_invalid", '{"citation": "SECRET_CORPUS"}')
    with caplog.at_level(logging.WARNING, logger="qa_service.answers"):
        _log_generator_diagnostics("answer_1", error, [])
    assert "excerpt_may_contain_corpus" not in caplog.text
    assert "SECRET_CORPUS" not in caplog.text
    assert "citation" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="qa_service.answers"):
        _log_generator_diagnostics(
            "answer_2", GeneratorFormatInvalid("claim_not_supported", "x"), []
        )
    assert caplog.text == ""
