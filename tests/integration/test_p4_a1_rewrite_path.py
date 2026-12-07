"""C1: follow-up pronouns are rewritten for retrieval on the production path.

The transport records every generation prompt. A rewriter-capable profile makes
``ConversationService`` ask it to turn a pronoun-only follow-up into a search
query; the returned hits must then come from that query while ``answer.question``
still records exactly what the user typed.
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

_DIGEST = "sha256:" + "c" * 64


class RecordingTransport:
    """Records prompts; a rewriter answer is scripted by the test."""

    def __init__(self) -> None:
        self.get_responses: dict[str, Mapping[str, Any]] = {}
        self.stream_calls: list[dict[str, Any]] = []
        self.rewrite_output = ""
        self.citation_ids: list[str] = []
        self.keyword_queries: list[str] = []
        self.chunk_text: dict[str, str] = {}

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
        self.stream_calls.append(dict(body))
        prompt = str(body.get("prompt", ""))
        if "standalone retrieval query" in prompt:
            payload = json.dumps({
                "kind": "resolved" if self.rewrite_output else "standalone",
                "query": self.rewrite_output,
            }, ensure_ascii=False)
            yield {"response": payload + "\n"}
            yield {"response": "", "done": True}
            return
        # Quote the first supplied evidence chunk verbatim so the support check
        # (verbatim containment) passes and the citation reflects this turn's
        # retrieval result.
        import json as _json
        import re

        chunk_ids = re.findall(r'"chunk_id":\s*"([^"]+)"', prompt)
        chunk_id = chunk_ids[0] if chunk_ids else ""
        text = self.chunk_text.get(chunk_id, "")
        if not text:
            raise AssertionError(f"no evidence text recorded for {chunk_id!r}")
        yield {
            "response": _json.dumps(
                {"text": text, "citation_ids": [chunk_id] if chunk_id else []},
                ensure_ascii=False,
            )
            + "\n"
        }
        yield {"response": "", "done": True}

    def stream_json(
        self, url: str, body: Mapping[str, Any]
    ) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


@pytest.fixture()
def rewrite_api(tmp_path: Path, monkeypatch):
    database = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(database).migrate("head"))
    app = create_app(
        Settings(
            mode="operational",
            organized_answers=False,  # Isolate rewrite behavior using the legacy evidence prompt.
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
        transport = RecordingTransport()
        service.swap_transport(transport)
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
            json={
                "kb_id": kb["kb_id"],
                "title": "安装",
                "text": "安装步骤：运行安装程序。\n\n回滚步骤：先停止服务，再恢复备份。",
            },
        )
        version = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()[-1]
        client.post(
            f"/v1/versions/{version['version_id']}/publish",
            json={"expected_active_version_id": version["version_id"]},
        )
        hits = client.post(
            "/v1/search", json={"question": "安装步骤", "top_k": 5}
        ).json()["hits"]
        install_hit = next(hit for hit in hits if "安装" in hit["text"])
        install_chunk = install_hit["chunk_id"]
        rollback_hits = client.post(
            "/v1/search", json={"question": "回滚", "top_k": 5}
        ).json()["hits"]
        rollback_hit = next(hit for hit in rollback_hits if "回滚" in hit["text"])
        rollback_chunk = rollback_hit["chunk_id"]
        transport.chunk_text = {
            install_chunk: install_hit["text"],
            rollback_chunk: rollback_hit["text"],
        }
        # The answer generator cites whichever chunk evidence retrieval chose.
        transport.citation_ids = [install_chunk]
        transport.resolve_citation = lambda: transport.citation_ids
        # Record every keyword query so the test can prove which text retrieval
        # actually used (not merely that a prompt existed).
        from qa_infrastructure.indexes import BM25Index

        original_search = BM25Index.search
        queries: list[str] = []

        async def recording_search(self, query, scope, k):  # noqa: ANN001, ANN202
            queries.append(str(query))
            return await original_search(self, query, scope, k)

        monkeypatch.setattr(BM25Index, "search", recording_search)
        transport.keyword_queries = queries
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
                    for role in (
                        "generator",
                        "support_checker",
                        "token_counter",
                        "rewriter",
                    )
                },
                "policy_default": "local_only",
            },
        ).json()
        yield client, transport, profile, install_chunk, rollback_chunk


def _wait(client: TestClient, answer_id: str) -> dict:
    current: dict = {}
    for _ in range(500):
        current = client.get(f"/v1/answers/{answer_id}").json()
        if current["status"] != "pending":
            break
        threading.Event().wait(0.02)
    # The terminal row is committed by the executor; wait for the segment row
    # to be readable before the next turn, otherwise history looks empty.
    import time

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        events = client.get(f"/v1/answers/{answer_id}/events").json()
        if any(item["event"] == "answer.completed" for item in events):
            history = client.get(
                f"/v1/answers/{answer_id}"
            ).json()
            if history.get("status") != "pending":
                return history
        threading.Event().wait(0.02)
    return current


def test_a_pronoun_follow_up_is_rewritten_for_retrieval_but_not_for_the_answer(
    rewrite_api,
) -> None:
    client, transport, profile, install_chunk, rollback_chunk = rewrite_api
    session = client.post(
        "/v1/sessions",
        json={"inference": {"profile_id": profile["profile_id"], "policy": "local_only"}},
    ).json()["session_id"]

    first = client.post(
        f"/v1/sessions/{session}/answers",
        json={"question": "安装步骤"},
    )
    assert first.status_code == 202, first.text
    first_id = first.json()["answer"]["answer_id"]
    first_answer = _wait(client, first_id)
    assert first_answer["status"] == "completed", first_answer
    # Wait until the completed turn is actually readable as history; the
    # terminal row and its segment commit in one transaction, but the next
    # request can otherwise race the executor's final write.
    import time

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        history = client.get(f"/v1/sessions/{session}/history").json()
        if any(item.get("terminal") == "completed" for item in history):
            break
        threading.Event().wait(0.02)
    else:
        raise AssertionError(f"first turn never became readable history: {history}")
    assert [item["question"] for item in history] == ["安装步骤"], history

    # The follow-up contains only a pronoun. The rewriter points it at the
    # rollback chunk, which the original wording would not retrieve.
    transport.rewrite_output = "回滚步骤 停止服务 恢复备份"
    second = client.post(
        f"/v1/sessions/{session}/answers",
        json={"question": "它怎么用？"},
    )
    assert second.status_code == 202, second.text
    answer = _wait(client, second.json()["answer"]["answer_id"])

    # The recorded answer keeps exactly what the user asked.
    assert answer["question"] == "它怎么用？"
    assert answer["status"] == "completed", answer
    # Retrieval for the follow-up searched with the rewritten text.
    assert any(transport.rewrite_output in q for q in transport.keyword_queries), (
        transport.keyword_queries
    )
    # The citation can only come from the rewritten query's chunk.
    assert [c["chunk_id"] for c in answer["citations"]] == [rollback_chunk], answer["citations"]
    prompts = [str(call.get("prompt", "")) for call in transport.stream_calls]
    generation_prompts = [p for p in prompts if "standalone retrieval query" not in p]
    assert any("PINNED_CONTEXT_JSON" in p for p in generation_prompts), generation_prompts
    assert any(
        json.loads(p.split("PINNED_CONTEXT_JSON:", 1)[1])["current_question"]
        == transport.rewrite_output
        for p in generation_prompts
    )
    del install_chunk


def test_without_a_rewriter_role_the_question_is_used_unchanged(rewrite_api) -> None:
    client, transport, _profile, _install, _rollback = rewrite_api
    # A profile without REWRITER is what the default deployment has.
    plain = client.post(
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
    session = client.post(
        "/v1/sessions",
        json={"inference": {"profile_id": plain["profile_id"], "policy": "local_only"}},
    ).json()["session_id"]
    transport.rewrite_output = "不应出现的改写"
    response = client.post(
        f"/v1/sessions/{session}/answers",
        json={"question": "它怎么用？"},
    )
    assert response.status_code == 202, response.text
    answer = _wait(client, response.json()["answer"]["answer_id"])
    assert answer["question"] == "它怎么用？"
    prompts = [str(call.get("prompt", "")) for call in transport.stream_calls]
    assert all("不应出现的改写" not in prompt for prompt in prompts), prompts


def test_a_completed_turn_is_readable_as_history_with_its_segment(rewrite_api) -> None:
    """SEG-1: a completed answer must pin its session history segment.

    Multi-turn context depends on the segment being durable; without it the
    next turn sees no history at all.
    """
    client, transport, profile, _install, _rollback = rewrite_api
    session = client.post(
        "/v1/sessions",
        json={"inference": {"profile_id": profile["profile_id"], "policy": "local_only"}},
    ).json()["session_id"]
    transport.rewrite_output = ""
    response = client.post(
        f"/v1/sessions/{session}/answers", json={"question": "安装步骤"}
    )
    assert response.status_code == 202, response.text
    answer = _wait(client, response.json()["answer"]["answer_id"])
    assert answer["status"] == "completed", answer

    import time

    deadline = time.monotonic() + 10
    history: list[dict] = []
    while time.monotonic() < deadline:
        history = client.get(f"/v1/sessions/{session}/history").json()
        completed = [item for item in history if item.get("terminal") == "completed"]
        if completed:
            break
        threading.Event().wait(0.02)
    assert completed, history
    assert completed[0]["question"] == "安装步骤"


@pytest.mark.parametrize(("enabled", "explicit"), [(True, False), (False, True)])
def test_deployment_rewrite_flag_controls_pinned_binding(rewrite_api, enabled, explicit):
    client, transport, profile, _, _ = rewrite_api
    service = client.app.state.container.model_runtime
    service._enable_query_rewrite = enabled
    if not explicit:
        roles = dict(profile["roles"])
        roles.pop("rewriter")
        response = client.post(
            "/v1/inference-profiles", json={"roles": roles, "policy_default": "local_only"},
        )
        assert response.is_success, response.text
        profile = response.json()
    response = client.post("/v1/ask", json={
        "question": "安装步骤", "inference": {"profile_id": profile["profile_id"]},
    })
    assert response.is_success, response.text
    answer = response.json()["answer"]
    assert ("rewriter" in {item["role"] for item in answer["binding"]["roles"]}) is enabled
    assert not any("standalone retrieval query" in call.get("prompt", "") for call in (
        transport.stream_calls
    ))
