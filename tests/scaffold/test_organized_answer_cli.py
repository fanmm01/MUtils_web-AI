"""Readable ask output shares the same evidence DTO as JSON, SSE and history."""

from __future__ import annotations

import copy
import json

import httpx
import pytest
from typer.testing import CliRunner

import qa_cli.main as cli
from qa_client import Client

runner = CliRunner()


def _answer(**patch) -> dict:
    def source(index: int, selected: bool) -> dict:
        return {
            "evidence_id": f"evidence_{index}", "ref": index * 3,
            "kb_name": "办事知识库", "document_title": f"办理说明 {index}",
            "selected": selected, "selection_reason": "用于办理时间" if selected else "未覆盖条件",
            "citation": {
                "citation_id": f"citation_{index}", "chunk_id": f"immutable_chunk_{index}",
                "quote": "办理需要15个工作日。" if selected else "额外候选原文。",
                "kb_id": "kb1", "version_id": "version_pinned", "revision_id": f"rev_{index}",
                "locator": {"kind": "markdown_lines", "start_line": index, "end_line": index + 1},
                "content_hash": "hash", "revision_digest": "sha256:" + "d" * 64,
                "detail_path": f"/v1/answers/a1/citations/immutable_chunk_{index}",
            },
        }

    sources = [source(1, True), source(2, False)]
    answer = {
        "answer_id": "a1", "session_id": "s1", "question": "多久？", "status": "completed",
        "text": "需要15个工作日。", "answer_mode": "partial", "trace_id": "trace_1",
        "incomplete": False, "coverage_note": "已覆盖时间，费用未找到依据。",
        "answer_points": [{"point_id": "p1", "text": "需要15个工作日。",
                           "citation_ids": ["immutable_chunk_1", "immutable_chunk_1"],
                           "status": "verified"}],
        "source_evidence": sources, "citations": [sources[0]["citation"]],
    }
    return {**answer, **patch}


class AnswerClient:
    def __init__(
        self,
        payload: dict,
        answers: list[dict] | None = None,
        *,
        contexts: dict | None = None,
        markdown: str | None = None,
    ) -> None:
        self.payload = payload
        self.answers = list(answers or [])
        self.asked: list[tuple[tuple, dict]] = []
        self.polled: list[str] = []
        self.contexts = contexts or {}
        self.markdown = markdown

    def ask(self, *args, **kwargs):
        self.asked.append((args, kwargs))
        return self.payload

    def get_answer(self, answer_id):
        self.polled.append(answer_id)
        return self.answers.pop(0) if self.answers else {"status": "pending"}

    def get_citation(self, answer_id, citation_id):
        return self.contexts.get(citation_id, {"context": None})

    def get_citation_markdown(self, answer_id, citation_id):
        return self.markdown or ""

    def citation_document_url(self, answer_id, citation_id, *, markdown=False):
        base = f"http://127.0.0.1:8000/v1/answers/{answer_id}/citations/{citation_id}/document"
        return base + ("?format=markdown" if markdown else "#citation")


def _handle() -> dict:
    return {"answer_id": "a1", "session_id": "s1", "status": "pending",
            "poll_url": "/v1/answers/a1", "events_url": "/v1/answers/a1/events",
            "retry_after_ms": 100}


def test_readable_refusal_explains_conflicting_evidence(monkeypatch):
    client = AnswerClient({
        "answer": _answer(
            status="refused", text="", answer_mode=None, answer_points=[],
            source_evidence=[], citations=[], coverage_note="",
            refusal_reason="conflicting_evidence",
        ),
    })
    monkeypatch.setattr(cli, "_client", lambda _: client)
    result = runner.invoke(cli.app, ["ask", "什么时候开放？"])
    assert result.exit_code == 0, result.output
    assert "当前资料存在冲突" in result.output
    assert "conflicting_evidence" not in result.output
    assert "额外候选原文" not in result.output


def test_readable_provider_failure_explains_retry_and_json_keeps_code(monkeypatch):
    client = AnswerClient({"answer": _answer(
        status="failed", error_code="PROVIDER_UNAVAILABLE", text="", answer_mode=None,
        answer_points=[], source_evidence=[], citations=[], coverage_note=None,
    )})
    monkeypatch.setattr(cli, "_client", lambda _: client)
    result = runner.invoke(cli.app, ["ask", "什么时候开放？"])
    assert result.exit_code == 0 and "请稍后重试" in result.output
    assert "PROVIDER_UNAVAILABLE" not in result.output
    machine = runner.invoke(cli.app, ["--json", "ask", "什么时候开放？"])
    assert json.loads(machine.output)["answer"]["error_code"] == "PROVIDER_UNAVAILABLE"


def test_readable_ask_shows_reading_context_and_pinned_links(monkeypatch, tmp_path) -> None:
    context = {
        "status": "mapped",
        "basis": "fixed-revision-normalized-text",
        "windows": [
            {
                "start_line": 1,
                "end_line": 2,
                "cited_ranges": [[1, 1]],
                "lines": [
                    {"line": 1, "text": "办理需要15个工作日。", "cited": True},
                    {"line": 2, "text": "下一行", "cited": False},
                ],
            }
        ],
        "cited_ranges": [[1, 1]],
        "document_path": "/v1/answers/a1/citations/citation_1/document",
        "document_markdown_path": "/v1/answers/a1/citations/citation_1/document?format=markdown",
    }
    client = AnswerClient(
        {"answer": _answer(), "handle": None},
        contexts={
            "citation_1": {
                "context": context,
                "document_path": "/v1/answers/a1/citations/citation_1/document",
                "document_markdown_path": (
                    "/v1/answers/a1/citations/citation_1/document?format=markdown"
                ),
            }
        },
        markdown="# 办理说明\n\n办理需要15个工作日。\n",
    )
    monkeypatch.setattr(cli, "_client", lambda ctx: client)
    result = runner.invoke(cli.app, ["ask", "多久？"])
    assert result.exit_code == 0, result.output
    base = "http://127.0.0.1:8000/v1/answers/a1/citations/citation_1/document"
    assert f"全文阅读：{base}" in result.output
    assert f"Markdown：{base}?format=markdown" in result.output
    assert "token" not in result.output.lower()
    assert "# 办理说明" not in result.output

    full = runner.invoke(cli.app, ["ask", "多久？", "--full-source"])
    assert full.exit_code == 0, full.output
    assert "# 办理说明" in full.output

    saved = runner.invoke(
        cli.app,
        ["ask", "多久？", "--full-source", "--source-output", str(tmp_path)],
    )
    assert saved.exit_code == 0, saved.output
    assert (tmp_path / "rev_1.md").read_text(encoding="utf-8") == client.markdown


def test_readable_ask_has_point_markers_full_originals_and_adoption(monkeypatch) -> None:
    client = AnswerClient({"answer": _answer(), "handle": None})
    monkeypatch.setattr(cli, "_client", lambda ctx: client)
    result = runner.invoke(cli.app, ["ask", "多久？"])
    assert result.exit_code == 0, result.output
    assert "AI 整理" in result.output
    assert "部分整理" in result.output
    assert "- 需要15个工作日。 [3]" in result.output
    assert result.output.count("- 需要15个工作日。") == 1
    assert "检索原文" in result.output
    for expected in ("办理说明 1", "办理说明 2", "额外候选原文", "version_pinned",
                     "rev_2", "第 2–3 行", "已被整理采用", "检索候选（未采用）", "费用未找到依据"):
        assert expected in result.output
    assert "immutable_chunk_1" not in result.output
    assert client.asked[0][1]["wait_seconds"] == 30.0


def test_source_only_does_not_invent_ai_text(monkeypatch) -> None:
    snapshot = _answer(text="", answer_points=[], answer_mode="source_only", citations=[])
    client = AnswerClient({"answer": snapshot, "handle": None})
    monkeypatch.setattr(cli, "_client", lambda ctx: client)
    result = runner.invoke(cli.app, ["ask", "多久？"])
    assert result.exit_code == 0
    ai_part, source_part = result.output.split("\n检索原文", 1)
    assert "仅提供检索原文" in ai_part
    assert "办理需要15个工作日" not in ai_part
    assert "办理需要15个工作日" in source_part
    assert "额外候选原文" in source_part
    assert "已被整理采用" not in source_part
    assert "已选资料（尚无通过的整理引用）" in source_part


def test_json_ask_preserves_the_complete_response_dto(monkeypatch) -> None:
    payload = {"answer": _answer(), "handle": None, "future_additive": {"value": 1}}
    before = copy.deepcopy(payload)
    monkeypatch.setattr(cli, "_client", lambda ctx: AnswerClient(payload))
    result = runner.invoke(cli.app, ["--json", "ask", "多久？"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == before
    assert payload == before
    assert "AI 整理" not in result.output


def test_wait_handle_polls_to_terminal_and_keeps_json_envelope(monkeypatch) -> None:
    final = _answer()
    client = AnswerClient({"answer": None, "handle": _handle(), "extra": "kept"},
                          [{"status": "pending"}, final])
    monkeypatch.setattr(cli, "_client", lambda ctx: client)
    clock = [0.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    result = runner.invoke(cli.app, ["--json", "ask", "多久？", "--wait-seconds", "0",
                                     "--follow-seconds", "1"])
    assert result.exit_code == 0, result.output
    assert client.polled == ["a1", "a1"]
    assert client.asked[0][1]["wait_seconds"] == 0
    assert json.loads(result.output) == {"answer": final, "handle": None, "extra": "kept"}


def test_follow_wait_is_bounded_and_returns_a_useful_handle(monkeypatch) -> None:
    client = AnswerClient({"answer": None, "handle": _handle()})
    monkeypatch.setattr(cli, "_client", lambda ctx: client)
    clock = [0.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    result = runner.invoke(cli.app, ["ask", "多久？", "--follow-seconds", "0.25"])
    assert result.exit_code == 0, result.output
    assert 1 <= len(client.polled) <= 3
    assert clock[0] == pytest.approx(0.25)
    assert "仍在处理中：a1" in result.output
    assert "/v1/answers/a1/events" in result.output
    assert "本次等待上限" in result.output


def test_zero_follow_returns_complete_json_handle_without_polling(monkeypatch) -> None:
    payload = {"answer": None, "handle": _handle()}
    client = AnswerClient(payload)
    monkeypatch.setattr(cli, "_client", lambda ctx: client)
    result = runner.invoke(cli.app, ["--json", "ask", "多久？", "--follow-seconds", "0"])
    assert result.exit_code == 0
    assert json.loads(result.output) == payload
    assert client.polled == []


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_interrupted_answers_show_verified_points_and_incomplete_state(monkeypatch, status) -> None:
    client = AnswerClient({"answer": _answer(status=status, incomplete=True,
                                            error_code="provider_timeout"), "handle": None})
    monkeypatch.setattr(cli, "_client", lambda ctx: client)
    result = runner.invoke(cli.app, ["ask", "多久？"])
    assert result.exit_code == 0
    assert "输出不完整" in result.output
    assert "需要15个工作日。 [3]" in result.output
    assert "额外候选原文" in result.output


def test_legacy_answer_and_other_commands_keep_their_outputs(monkeypatch) -> None:
    legacy = {"answer_id": "a1", "status": "completed", "text": "旧正文",
              "citations": _answer()["citations"]}
    client = AnswerClient({"answer": legacy, "handle": None})
    monkeypatch.setattr(cli, "_client", lambda ctx: client)
    result = runner.invoke(cli.app, ["ask", "多久？"])
    assert result.exit_code == 0
    assert "旧正文" in result.output
    assert "办理需要15个工作日" in result.output
    assert "采纳：回答引用" in result.output

    class Management:
        def list_kbs(self):
            return {"items": [{"name": "旧命令"}]}

    monkeypatch.setattr(cli, "_client", lambda ctx: Management())
    result = runner.invoke(cli.app, ["kb", "list"])
    assert json.loads(result.output) == {"items": [{"name": "旧命令"}]}


def test_python_sdk_passthrough_and_wait_timeout_margin() -> None:
    payload = {"answer": _answer(), "handle": None}
    requests: list[httpx.Request] = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=payload)

    with Client("http://test", timeout=30, transport=httpx.MockTransport(handler)) as client:
        assert client.ask("多久？", wait_seconds=120) == payload
        assert requests[-1].extensions["timeout"]["read"] == 125
        assert requests[-1].extensions["timeout"]["connect"] == 30
        client.get_answer("a1")
        assert requests[-1].extensions["timeout"]["read"] == 30
    with Client("http://test", timeout=200, transport=httpx.MockTransport(handler)) as client:
        client.ask("多久？", wait_seconds=30)
        assert requests[-1].extensions["timeout"]["read"] == 200
