"""A1 answer-event SSE drains: terminal row without event, idle keep-alive.

These call the route handler directly so the stream's final-drain and
keep-alive branches are deterministic. The real persisted-event path is covered
by ``test_a1_async_answers.py``.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from fastapi.responses import StreamingResponse

from qa_contracts.answers import Answer, AnswerTerminal
from qa_contracts.models import AccessScope
from qa_service.routes import answers as answers_module


def _event(seq: int, name: str = "answer.delta") -> SimpleNamespace:
    return SimpleNamespace(
        seq=seq, event=name, model_dump=lambda mode="json": {"seq": seq, "event": name}
    )


class _Conversations:
    def __init__(self) -> None:
        self.status = AnswerTerminal.PENDING
        self.batches: list[list] = []
        self.calls = 0

    async def answer_events(self, answer_id, principal, after=0, limit=200, access=None):
        self.calls += 1
        return self.batches.pop(0) if self.batches else []

    async def get_answer(self, answer_id, principal, access=None):
        return Answer(
            answer_id=answer_id,
            session_id="s",
            question="q",
            status=self.status,
        )


def _request(accept: str | None, last_event_id: str | None = None) -> SimpleNamespace:
    headers = {}
    if accept is not None:
        headers["Accept"] = accept
    if last_event_id is not None:
        headers["Last-Event-ID"] = last_event_id
    return SimpleNamespace(headers=headers)


def _install(monkeypatch, conversations: _Conversations) -> None:
    async def fake_services_for(container):
        return SimpleNamespace(conversations=conversations)

    monkeypatch.setattr(answers_module, "services_for", fake_services_for)


def _call(conversations: _Conversations, request, principal=None):
    # Every event read now carries the caller's current scope (§3.2.6), so the
    # fake service is called with the same five arguments the route uses.
    return asyncio.run(
        answers_module.answer_events(
            "a1",
            request,
            SimpleNamespace(),
            principal or object(),
            AccessScope(principal_id="owner", kb_ids=["kb1"]),
        )
    )


async def _collect(response: StreamingResponse, limit: int = 20) -> str:
    chunks: list[str] = []
    iterator = response.body_iterator
    try:
        async for chunk in iterator:
            chunks.append(str(chunk))
            if len(chunks) >= limit:
                break
    finally:
        aclose = getattr(iterator, "aclose", None)
        if aclose is not None:
            await aclose()
    return "".join(chunks)


def test_sse_drains_a_terminal_row_whose_event_was_written_after_the_first_read(
    monkeypatch,
) -> None:
    conversations = _Conversations()
    conversations.status = AnswerTerminal.COMPLETED
    # Initial replay is empty; the final drain returns the committed terminal.
    conversations.batches = [[], [_event(1, "answer.completed")]]
    _install(monkeypatch, conversations)
    monkeypatch.setattr(answers_module, "SSE_POLL_SECONDS", 0)
    response = _call(conversations, _request("text/event-stream"))
    assert isinstance(response, StreamingResponse)
    text = asyncio.run(_collect(response))
    assert "event: answer.completed" in text


def test_sse_returns_on_a_terminal_row_with_no_remaining_event(monkeypatch) -> None:
    conversations = _Conversations()
    conversations.status = AnswerTerminal.COMPLETED
    conversations.batches = [[], []]
    _install(monkeypatch, conversations)
    monkeypatch.setattr(answers_module, "SSE_POLL_SECONDS", 0)
    response = _call(conversations, _request("text/event-stream"))
    text = asyncio.run(_collect(response))
    assert text == ""


def test_sse_replays_the_initial_batch_and_stops_on_a_terminal_event(monkeypatch) -> None:
    conversations = _Conversations()
    conversations.batches = [[_event(1), _event(2, "answer.refused")]]
    _install(monkeypatch, conversations)
    response = _call(conversations, _request("text/event-stream"))
    text = asyncio.run(_collect(response))
    assert "id: 1" in text
    assert "event: answer.refused" in text
    assert text.count("event:") == 2


def test_sse_idle_keep_alive_is_a_comment_not_a_terminal(monkeypatch) -> None:
    conversations = _Conversations()
    calls = {"n": 0}

    async def answer_events(answer_id, principal, after=0, limit=200, access=None):
        calls["n"] += 1
        if calls["n"] >= 3:
            return [_event(9, "answer.completed")]
        return []

    conversations.answer_events = answer_events  # type: ignore[method-assign]
    _install(monkeypatch, conversations)
    monkeypatch.setattr(answers_module, "SSE_POLL_SECONDS", 0)
    monkeypatch.setattr(answers_module, "SSE_IDLE_SECONDS", -1.0)
    response = _call(conversations, _request("text/event-stream"))
    text = asyncio.run(_collect(response))
    assert ": keep-alive" in text
    assert text.count("event:") == 1
    assert "event: answer.completed" in text


def test_sse_cursor_filters_events_and_rejects_a_non_integer(monkeypatch) -> None:
    conversations = _Conversations()
    seen: list[int] = []

    async def answer_events(answer_id, principal, after=0, limit=200, access=None):
        seen.append(after)
        return []

    conversations.answer_events = answer_events  # type: ignore[method-assign]
    conversations.status = AnswerTerminal.COMPLETED
    _install(monkeypatch, conversations)
    from qa_contracts.errors import ValidationFailed

    try:
        _call(conversations, _request("text/event-stream", "not-an-int"))
    except ValidationFailed:
        pass
    else:
        raise AssertionError("non-integer Last-Event-ID must fail validation")
    response = _call(conversations, _request("text/event-stream", "7"))
    asyncio.run(_collect(response))
    assert seen and set(seen) == {7}


def test_json_replay_shape_is_stable(monkeypatch) -> None:
    conversations = _Conversations()
    conversations.batches = [[_event(1)]]
    _install(monkeypatch, conversations)
    response = _call(conversations, _request(None))
    assert response == [
        {"id": 1, "event": "answer.delta", "data": {"seq": 1, "event": "answer.delta"}}
    ]
    assert json.dumps(response)
