"""Organized answers over real routes, snapshots, model audits and durable replay."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from qa_contracts.answers import (
    Answer,
    AnswerDeltaData,
    AnswerDeltaV2,
    AnswerTerminal,
    PinnedTurn,
)
from qa_contracts.errors import ProviderUnavailable
from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import ChunkingSettings, Settings

_DIGEST = "sha256:" + "b" * 64


class Transport:
    def __init__(self):
        self.calls = []
        self.empty = False
        self.fail_after_point = False
        self.abandon_repair = False
        self.add_invalid_point = False
        self.followup = {"kind": "standalone", "query": ""}

    async def get(self, url):
        if url.endswith("/api/tags"):
            return {"models": [{"name": "small:1", "digest": _DIGEST}]}
        if url.endswith("/api/version"):
            return {"version": "test"}
        raise ProviderUnavailable("unrecorded request")

    def stream_json(self, url, body):
        return self._stream(url, body)

    async def _stream(self, url, body):
        self.calls.append(body)
        prompt = body["prompt"]
        if "CURRENT_QUESTION_JSON:" in prompt:
            response = self.followup
        elif "REPAIR_DATA_JSON:" in prompt:
            data = json.loads(prompt.split("REPAIR_DATA_JSON:", 1)[1])
            targets = list(dict.fromkeys(issue["point_id"] for issue in data["errors"]))
            response = {
                "repairs": [
                    {"point_id": target, "text": "办理时间为15个工作日。", "citation_ids": ["1"]}
                    for target in targets if not self.abandon_repair
                ],
                "abandoned": targets if self.abandon_repair else [],
            }
        elif '"selected"' in prompt:
            response = {"selected": [] if self.empty else [1]}
        elif self.fail_after_point:
            yield {"response": '{"points":[{"text":"申请需要身份证。","citation_ids":["1"]}'}
            raise ProviderUnavailable("connection interrupted")
        elif "多少个工作日" in prompt:
            response = {"points": [{"text": "办理时间为15个工作日。", "citation_ids": ["1"]}]}
            if self.add_invalid_point:
                response["points"].append({"text": "办理时间为30个工作日。", "citation_ids": ["1"]})
        else:
            response = {
                "points": [
                    {"text": "申请需要身份证。", "citation_ids": ["1"]},
                    {"text": "办理时间为30个工作日。", "citation_ids": ["1"]},
                ]
            }
        yield {"response": json.dumps(response, ensure_ascii=False)}
        yield {"done": True, "response": ""}


@pytest.fixture()
def api(tmp_path: Path):
    data_dir = tmp_path / "data"
    asyncio.run(SQLiteStore(data_dir / "qa.sqlite3").migrate("head"))
    app = create_app(
        Settings(
            mode="operational",
            data_dir=data_dir,
            organized_answers=True,
            debug_trace="local",
            trace_launch_id="integration",
            runtime_targets=[{"target_id": "local", "kind": "ollama"}],
            runtime_endpoints={"local": "http://127.0.0.1:11434"},
            chunking=ChunkingSettings(target_tokens=120, overlap_tokens=20),
        )
    )
    transport = Transport()
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        from qa_service.models import build_model_runtime

        models = build_model_runtime(app.state.container)
        models.swap_transport(transport)
        kb = client.post("/v1/kbs", json={"name": "办理", "description": "办理材料和时间"}).json()
        document = client.post(
            f"/v1/kbs/{kb['kb_id']}/documents",
            json={
                "kb_id": kb["kb_id"],
                "title": "办理指引",
                "text": "申请需要身份证。办理时间为15个工作日。",
            },
        )
        assert document.status_code == 202, document.text
        profile = client.post(
            "/v1/inference-profiles",
            json={
                "roles": {
                    role: {
                        "model_id": "local:small:1",
                        "exact_tag": "small:1",
                        "digest": _DIGEST,
                        "identity_status": "resolved",
                        "runtime_target_id": "local",
                    } for role in ("generator", "rewriter")
                },
                "policy_default": "local_only",
            },
        ).json()
        inference = {"profile_id": profile["profile_id"], "policy": "local_only"}
        session = client.post("/v1/sessions", json={"inference": inference}).json()
        yield client, transport, session, kb, data_dir


def ask(client, session, kb, question="办理时间和申请材料是什么？"):
    response = client.post(
        "/v1/ask",
        json={
            "session_id": session["session_id"],
            "question": question,
            "selection": {"mode": "explicit", "targets": [{"kb_id": kb["kb_id"]}]},
            "wait_seconds": 20,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["answer"]


def test_repair_persists_originals_points_audits_and_trace(api):
    client, transport, session, kb, data_dir = api
    answer = ask(client, session, kb)
    assert answer["status"] == "completed" and answer["answer_mode"] == "organized"
    assert len(answer["answer_points"]) == 2 and "30" not in answer["text"]
    assert len(transport.calls) == 3
    assert all(body["think"] is False and body["format"] for body in transport.calls)
    assert all(body["options"]["temperature"] == 0 for body in transport.calls)
    answer_id = answer["answer_id"]
    restored = client.get(f"/v1/answers/{answer_id}").json()
    assert restored["answer_points"] == answer["answer_points"]
    history = client.get(f"/v1/sessions/{session['session_id']}/history").json()
    turns = history if isinstance(history, list) else history.get("turns", [])
    assert turns[0]["source_evidence"] == answer["source_evidence"]
    citation_id = answer["source_evidence"][0]["citation"]["citation_id"]
    detail = client.get(f"/v1/answers/{answer_id}/citations/{citation_id}")
    assert detail.status_code == 200
    assert detail.json()["document_title"] == "办理指引"
    events = [item["data"] for item in client.get(f"/v1/answers/{answer_id}/events").json()]
    assert sum(event["event"] == "answer.completed" for event in events) == 1
    assert (
        "".join(event["data"]["text"] for event in events if event["event"] == "answer.delta")
        == answer["text"]
    )
    trace_paths = list((data_dir / "logs" / "traces").rglob("*.json"))
    payloads = [path.read_text(encoding="utf-8") for path in trace_paths]
    assert any("numeric_mismatch" in payload for payload in payloads)
    assert any("raw_output" in payload for payload in payloads)


def test_source_only_keeps_candidate_detail_and_is_not_pinned_history(api):
    client, transport, session, kb, _ = api
    transport.empty = True
    answer = ask(client, session, kb)
    assert answer["status"] == "completed" and answer["answer_mode"] == "source_only"
    assert answer["text"] == "" and answer["source_evidence"]
    assert len(transport.calls) == 1
    source = answer["source_evidence"][0]
    detail = client.get(source["citation"]["detail_path"])
    assert detail.status_code == 200
    repository = client.app.state.container.conversations
    turns = client.portal.call(repository.list_turns, session["session_id"])
    assert not isinstance(turns[0], PinnedTurn)
    issues = client.get("/v1/issues").json()
    assert len(issues) == 1
    assert issues[0]["answer_id"] == answer["answer_id"]
    assert issues[0]["source"] == "unanswered_answer"
    assert issues[0]["reason"] == "source_only"
    feedback = client.post(
        f"/v1/answers/{answer['answer_id']}/feedback",
        json={"rating": "dislike", "idempotency_key": "item7-source-only"},
    ).json()
    merged = client.get("/v1/issues").json()
    assert len(merged) == 1
    assert merged[0]["issue_id"] == issues[0]["issue_id"]
    assert merged[0]["feedback_id"] == feedback["feedback_id"]
    assert merged[0]["source"] == "unanswered_answer"
    assert merged[0]["reason"] == "source_only"


def test_partial_answer_covering_the_question_does_not_open_an_issue(api):
    client, transport, session, kb, _ = api
    transport.add_invalid_point = transport.abandon_repair = True
    answer = ask(client, session, kb, "办理时间是多少个工作日？")
    assert answer["answer_mode"] == "partial"
    assert answer["text"] == "办理时间为15个工作日。\n"
    assert answer["unanswered_facets"] == []
    assert client.get("/v1/issues").json() == []


def test_provider_interruption_preserves_verified_prefix_in_row_and_terminal(api):
    client, transport, session, kb, _ = api
    transport.fail_after_point = True
    answer = ask(client, session, kb)
    assert answer["status"] == "failed" and answer["incomplete"]
    assert answer["text"] == "申请需要身份证。\n"
    assert answer["answer_points"] and answer["source_evidence"]
    assert len(transport.calls) == 2
    events = [
        item["data"] for item in client.get(f"/v1/answers/{answer['answer_id']}/events").json()
    ]
    terminal = events[-1]
    assert terminal["event"] == "answer.failed"
    assert terminal["data"]["answer"]["text"] == answer["text"]
    assert terminal["data"]["incomplete"]


@pytest.mark.parametrize("degradation", ["source_only", "partial", "failed"])
def test_followup_uses_only_the_question_from_a_degraded_predecessor(api, degradation):
    client, transport, session, kb, _ = api
    transport.empty = degradation == "source_only"
    transport.abandon_repair = degradation == "partial"
    transport.fail_after_point = degradation == "failed"
    first = ask(client, session, kb)
    assert degradation in (first["status"], first["answer_mode"])
    issues = client.get("/v1/issues").json()
    if degradation == "partial":
        assert first["unanswered_facets"] == ["办理时间"]
        assert len(issues) == 1
        assert issues[0]["answer_id"] == first["answer_id"]
        assert issues[0]["reason"] == "unanswered_facets"
    elif degradation == "failed":
        assert issues == []
    transport.empty = transport.fail_after_point = transport.abandon_repair = False
    transport.followup = {"kind": "resolved", "query": "这个申请的办理时间是多少个工作日？"}
    answer = ask(client, session, kb, "它的办理时间是多少个工作日？")
    assert answer["status"] == "completed" and answer["answer_mode"] == "organized"
    assert answer["text"] == "办理时间为15个工作日。\n"
    assert answer["question"] == "它的办理时间是多少个工作日？"
    assert answer["citations"]
    rewrite = next(call["prompt"] for call in transport.calls if "HISTORY_JSON:" in call["prompt"])
    history = json.loads(rewrite.split("HISTORY_JSON:", 1)[1].split("\n", 1)[0])
    assert history == [{"question": first["question"]}]


def test_followup_does_not_carry_predecessor_across_active_snapshot_change(api):
    client, transport, session, kb, _ = api
    first = ask(client, session, kb)
    response = client.post(f"/v1/kbs/{kb['kb_id']}/documents", json={
        "kb_id": kb["kb_id"], "title": "更新说明", "text": "新版本的附注。",
    })
    assert response.status_code == 202, response.text
    assert client.get(f"/v1/kbs/{kb['kb_id']}").json()["active_version_id"] != (
        first["resolved_scope"]["targets"][0]["version_id"]
    )
    followup = ask(client, session, kb, "它的办理时间是多少？")
    assert followup["status"] == "refused"
    assert followup["refusal_reason"] == "needs_clarification"
    assert not any("HISTORY_JSON:" in call["prompt"] for call in transport.calls)


def test_concurrent_sessions_keep_followup_context_isolated(api):
    client, transport, session, kb, _ = api
    ask(client, session, kb)
    new = client.post("/v1/sessions", json={"inference": session["inference"]}).json()
    transport.followup = {"kind": "resolved", "query": "这个申请的办理时间是多少个工作日？"}
    question = "它的办理时间是多少个工作日？"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(ask, client, session, kb, question)
        second = pool.submit(ask, client, new, kb, question)
        assert first.result()["text"] == "办理时间为15个工作日。\n"
        isolated = second.result()
    assert isolated["status"] == "refused" and isolated["refusal_reason"] == "needs_clarification"
    assert not isolated["citations"]
    assert sum("HISTORY_JSON:" in call["prompt"] for call in transport.calls) == 1


def test_citation_detail_serves_pinned_reading_and_full_markdown(api):
    """The reader and Markdown export come from the answer's fixed snapshot."""
    client, _, session, kb, _ = api
    answer = ask(client, session, kb)
    citation = answer["source_evidence"][0]["citation"]
    detail = client.get(f"/v1/answers/{answer['answer_id']}/citations/{citation['citation_id']}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    context = body["context"]
    assert context["status"] == "mapped"
    assert context["cited_ranges"]
    lines = [
        line
        for window in context["windows"]
        for line in window["lines"]
    ]
    assert any(line["cited"] for line in lines)
    assert any("15个工作日" in line["text"] for line in lines if line["cited"])
    assert body["document_path"].endswith("/document")
    assert body["document_markdown_path"].endswith("?format=markdown")

    page = client.get(body["document_path"])
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert page.headers["cache-control"] == "private, no-store"
    assert 'id="citation"' in page.text
    assert "15个工作日" in page.text

    markdown = client.get(body["document_markdown_path"])
    assert markdown.status_code == 200
    assert markdown.headers["content-type"].startswith("text/markdown")
    assert "15个工作日" in markdown.text
    assert markdown.headers["cache-control"] == "private, no-store"


def test_citation_reader_rejects_unknown_format_and_unknown_citation(api):
    client, _, session, kb, _ = api
    answer = ask(client, session, kb)
    citation = answer["source_evidence"][0]["citation"]
    base = f"/v1/answers/{answer['answer_id']}/citations/{citation['citation_id']}/document"
    bad = client.get(base, params={"format": "pdf"})
    assert bad.status_code == 422
    missing = client.get(
        f"/v1/answers/{answer['answer_id']}/citations/not-a-citation/document"
    )
    assert missing.status_code == 404


def test_cancel_after_executor_lost_restores_verified_events(api):
    """Process restart must not erase already persisted verified deltas."""
    client, _, session, kb, _ = api
    original = ask(client, session, kb)
    store = client.app.state.container.store
    answer_id = original["answer_id"]
    pending = Answer.model_validate(original).model_copy(update={"status": AnswerTerminal.PENDING})
    client.portal.call(
        store.execute,
        "DELETE FROM answer_events WHERE answer_id = ? AND event LIKE ?",
        (answer_id, '%"event":"answer.completed"%'),
    )
    client.portal.call(
        store.execute,
        "UPDATE answers SET status = 'pending', answer = ? WHERE answer_id = ?",
        (
            pending.model_copy(
                update={"text": "", "answer_points": [], "citations": []}
            ).model_dump_json(),
            answer_id,
        ),
    )
    response = client.post(f"/v1/answers/{answer_id}/cancel")
    assert response.status_code == 200, response.text
    cancelled = response.json()
    assert cancelled["status"] == "cancelled" and cancelled["incomplete"]
    assert cancelled["text"] == original["text"]
    assert cancelled["answer_points"] == original["answer_points"]
    assert cancelled["source_evidence"]
    events = [row["data"] for row in client.get(f"/v1/answers/{answer_id}/events").json()]
    assert events[-1]["event"] == "answer.cancelled"
    assert events[-1]["data"]["answer"]["text"] == cancelled["text"]
    assert (
        sum(
            row["event"] in {"answer.completed", "answer.cancelled", "answer.failed"}
            for row in events
        )
        == 1
    )


def test_cancel_during_event_write_uses_only_persisted_prefix(api, monkeypatch):
    """Cancellation between core yield and DB write keeps DB/SSE snapshots equal."""
    from qa_infrastructure.repositories import SQLiteConversationRepository
    from qa_service.business import services

    client, _, session, kb, _ = api
    original = ask(client, session, kb)
    bundle = client.portal.call(services, client.app.state.container)
    conversations = bundle.conversations
    repository = client.app.state.container.conversations
    answer_id = original["answer_id"]
    original_events = client.portal.call(repository.read_events, answer_id, 0, 10000)
    prefix = [event for event in original_events if event.event != "answer.completed"]
    next_seq = prefix[-1].seq + 1
    extra = AnswerDeltaV2(
        answer_id=answer_id,
        session_id=session["session_id"],
        seq=next_seq,
        scope_revision=prefix[-1].scope_revision,
        inference_revision=prefix[-1].inference_revision,
        binding_id=prefix[-1].binding_id,
        scope_id=prefix[-1].scope_id,
        data=AnswerDeltaData(
            sentence_id="unpersisted",
            point_id="unpersisted",
            text="未完成写入的内容",
            citation_ids=[original["citations"][0]["citation_id"]],
        ),
    )
    store = client.app.state.container.store
    pending = Answer.model_validate(original).model_copy(
        update={
            "status": AnswerTerminal.PENDING,
            "text": "",
            "answer_points": [],
            "citations": [],
        }
    )
    client.portal.call(
        store.execute,
        "DELETE FROM answer_events WHERE answer_id = ? AND seq = ?",
        (answer_id, original_events[-1].seq),
    )
    client.portal.call(
        store.execute,
        "UPDATE answers SET status = 'pending', answer = ? WHERE answer_id = ?",
        (pending.model_dump_json(), answer_id),
    )
    old_append = SQLiteConversationRepository.append_event

    async def cancelled_append(self, owner_id, event):
        if owner_id == answer_id and event.event == "answer.delta":
            raise asyncio.CancelledError()
        return await old_append(self, owner_id, event)

    async def event_stream(*args, **kwargs):
        yield extra

    monkeypatch.setattr(SQLiteConversationRepository, "append_event", cancelled_append)
    monkeypatch.setattr(conversations._qa, "answer_selected", event_stream)

    async def execute_cancelled():
        with pytest.raises(asyncio.CancelledError):
            await conversations.execute(answer_id)

    client.portal.call(execute_cancelled)
    restored = client.get(f"/v1/answers/{answer_id}").json()
    assert restored["status"] == "cancelled" and restored["text"] == original["text"]
    assert "未完成写入" not in restored["text"]
    assert restored["source_evidence"] and restored["incomplete"]
    assert all(source["selected"] for source in restored["source_evidence"])
