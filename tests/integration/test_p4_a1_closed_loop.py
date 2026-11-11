"""P4-A1: the feedback → supplement → publish → retest → resolve loop without a UI.

The Python SDK and CLI are exercised over the *real* ASGI app (only the model
transport is a recording fake), so this is the non-web path the P4 exit gate
requires: search, ask, SSE, citation, feedback, retest and resolution must all
work from a terminal.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from qa_cli.main import app as cli_app
from qa_client import Client
from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import ChunkingSettings, Settings

_DIGEST = "sha256:" + "a" * 64


class LoopTransport:
    """Fake Ollama transport: discovery, embedding-free generation, no network."""

    def __init__(self) -> None:
        self.get_responses: dict[str, Mapping[str, Any]] = {
            "http://127.0.0.1:11434/api/version": {"version": "0.17.5"},
            "http://127.0.0.1:11434/api/tags": {
                "models": [{"name": "qwen3:8b", "digest": _DIGEST}]
            },
        }
        self.citation_ids: list[str] = []
        self.answer_text = "运行安装程序。"
        self.stream_calls = 0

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
        self.stream_calls += 1
        yield {
            "response": json.dumps(
                {"text": self.answer_text, "citation_ids": self.citation_ids},
                ensure_ascii=False,
            )
            + "\n"
        }
        yield {"response": "", "done": True}

    def stream_json(
        self, url: str, body: Mapping[str, Any]
    ) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


def _asgi_transport(client: TestClient) -> httpx.BaseTransport:
    """Synchronous bridge so the real SDK drives the real ASGI app."""

    inner = httpx.ASGITransport(app=client.app)  # type: ignore[attr-defined]

    class _SyncTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            async def call() -> httpx.Response:
                return await inner.handle_async_request(request)

            response = asyncio.run(call())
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


@pytest.fixture()
def loop_api(tmp_path: Path):
    database = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(database).migrate("head"))
    settings = Settings(
        mode="operational",
        organized_answers=False,  # Recorded transport implements the legacy JSONL protocol.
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
        transport = LoopTransport()
        services.swap_transport(transport)
        client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
        yield client, transport


def _publish(client: TestClient, title: str, text: str) -> dict:
    kb = client.post("/v1/kbs", json={"name": title, "description": title}).json()
    client.post(
        f"/v1/kbs/{kb['kb_id']}/documents",
        json={"kb_id": kb["kb_id"], "title": title, "text": text},
    )
    version = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()[-1]["version_id"]
    # The edit published this version itself; replay the CAS as a no-op so the
    # helper still returns the published snapshot the callers inspect.
    published = client.post(
        f"/v1/versions/{version}/publish", json={"expected_active_version_id": version}
    )
    assert published.status_code == 200, published.text
    return published.json()


def _profile(client: TestClient) -> dict:
    created = client.post(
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
    )
    assert created.status_code == 201, created.text
    return created.json()


def test_python_sdk_closes_the_feedback_loop_without_a_browser(loop_api) -> None:
    client, transport = loop_api
    kb = client.post("/v1/kbs", json={"name": "产品", "description": "安装"}).json()
    client.post(
        f"/v1/kbs/{kb['kb_id']}/documents",
        json={"kb_id": kb["kb_id"], "title": "安装", "text": "安装步骤：运行安装程序。"},
    )
    first_version = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()[-1]
    client.post(
        f"/v1/versions/{first_version['version_id']}/publish",
        json={"expected_active_version_id": first_version["version_id"]},
    )
    profile = _profile(client)

    with Client("http://testserver", transport=_asgi_transport(client)) as sdk:
        # 1. search and ask over HTTP
        hits = sdk.search("安装步骤", top_k=5)["hits"]
        assert hits
        chunk_id = hits[0]["chunk_id"]
        transport.citation_ids = [chunk_id]
        asked = sdk.ask(
            "安装步骤",
            inference={"profile_id": profile["profile_id"], "policy": "local_only"},
            idempotency_key="sdk-ask",
        )
        answer = asked["answer"]
        assert answer["status"] == "completed", asked
        answer_id = answer["answer_id"]
        citation_id = answer["citations"][0]["citation_id"]

        # 2. citation detail and SSE replay are the same immutable evidence
        detail = sdk.get_citation(answer_id, citation_id)
        assert detail["citation"]["version_id"] == first_version["version_id"]
        events = list(sdk.subscribe_answer(answer_id))
        assert events[0].event == "answer.accepted"
        assert events[-1].event == "answer.completed"
        assert sdk.get_answer(answer_id)["status"] == "completed"

        # 3. feedback with an idempotency key, issue provenance
        feedback = sdk.submit_feedback(
            answer_id,
            {"rating": "dislike", "comment": "缺少回滚步骤", "idempotency_key": "sdk-fb"},
        )
        replay = sdk.submit_feedback(
            answer_id,
            {"rating": "dislike", "comment": "缺少回滚步骤", "idempotency_key": "sdk-fb"},
        )
        assert replay["feedback_id"] == feedback["feedback_id"]
        issue = sdk.list_issues()[0]
        assert issue["feedback_id"] == feedback["feedback_id"]
        assert issue["source"] == "user_dislike"

        # 4. the operator supplements and publishes a second version
        client.post(
            f"/v1/kbs/{kb['kb_id']}/documents",
            json={"kb_id": kb["kb_id"], "title": "回滚", "text": "回滚步骤：先停止服务。"},
        )
        second_version = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()[-1]
        # The supplement published automatically; the CAS replay is a no-op.
        published = client.post(
            f"/v1/versions/{second_version['version_id']}/publish",
            json={"expected_active_version_id": second_version["version_id"]},
        )
        assert published.status_code == 200, published.text
        linked_revision = next(
            revision
            for document_id, revision in published.json()["document_revisions"].items()
            if document_id not in first_version["document_revisions"]
        )

        # 5. retest through the SDK, then resolve with the new revision
        retested = sdk.retest_issue(issue["issue_id"], {
            "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
        })
        retest_answer = retested["answer"]
        assert retest_answer is not None
        current = sdk.get_issue(issue["issue_id"])
        assert current["retest_answer_id"] == retest_answer["answer_id"]
        resolved = sdk.resolve_issue(
            issue["issue_id"],
            {
                "status": "resolved",
                "note": "已补回滚步骤并复测",
                "expected_revision": current["revision"],
                "linked_version_id": second_version["version_id"],
                "linked_revision_id": linked_revision,
            },
        )
        assert resolved["status"] == "resolved"
        assert resolved["retest_answer_id"] == retest_answer["answer_id"]

        # 6. the original citation is still pinned to the first version
        assert sdk.get_citation(answer_id, citation_id) == detail


def test_cli_drives_the_whole_loop(loop_api, monkeypatch) -> None:
    import qa_cli.main as cli

    client, transport = loop_api
    snapshot = _publish(client, "CLI 产品", "安装步骤：运行安装程序。")
    profile = _profile(client)
    transport.citation_ids = [
        client.post(
            "/v1/search",
            json={
                "question": "安装步骤",
                "top_k": 5,
                "selection": {
                    "mode": "explicit",
                    "targets": [{
                        "kb_id": snapshot["kb_id"],
                        "version_id": snapshot["version_id"],
                    }],
                },
            },
        ).json()["hits"][0]["chunk_id"]
    ]
    transport_bridge = _asgi_transport(client)
    real_client = cli.Client

    def factory(base_url: str, credential: str | None = None, timeout: float = 30.0):
        return real_client(base_url, credential, timeout, transport=transport_bridge)

    monkeypatch.setattr(cli, "Client", factory)
    runner = CliRunner()

    def run(*args: str, allow_failure: bool = False) -> dict | list:
        result = runner.invoke(cli_app, ["--json", *args])
        if not allow_failure:
            assert result.exit_code == 0, (args, result.output, repr(result.exception))
        output = result.output.strip()
        try:
            return json.loads(output)
        except json.JSONDecodeError:
            return output  # type: ignore[return-value]

    search = run("search", "安装步骤", "--top-k", "5", "--kb", snapshot["kb_id"])
    assert search["hits"]
    asked = run(
        "ask", "安装步骤",
        "--kb", snapshot["kb_id"],
        "--inference-profile", profile["profile_id"],
        "--idempotency-key", "cli-ask",
    )
    answer = asked["answer"]
    assert answer["status"] == "completed", asked
    feedback = run(
        "feedback", "submit", answer["answer_id"],
        "--rating", "dislike", "--comment", "CLI 反馈",
        "--idempotency-key", "cli-fb",
    )
    issue = run("feedback", "issues", "--limit", "5")[0]
    assert issue["feedback_id"] == feedback["feedback_id"]
    fetched = run("feedback", "issue", issue["issue_id"])
    assert fetched["issue_id"] == issue["issue_id"]
    retested = run("feedback", "retest", issue["issue_id"], "--profile-id", profile["profile_id"])
    assert retested["answer"] is not None
    current = run("feedback", "issue", issue["issue_id"])
    resolved = run(
        "feedback", "resolve", issue["issue_id"],
        "--expected-revision", str(current["revision"]),
        "--note", "CLI 已复核",
    )
    assert resolved["status"] == "resolved"
    assert resolved["resolution_note"] == "CLI 已复核"


def test_client_reports_conflicts_instead_of_retrying_blindly(loop_api) -> None:
    """A stale issue revision is a typed 409 error, never a silent success."""
    from qa_client import QAError

    client, _transport = loop_api
    _publish(client, "冲突", "正文。")
    profile = _profile(client)
    asked = client.post(
        "/v1/ask",
        json={"question": "正文", "inference": {"profile_id": profile["profile_id"]}},
        headers={"Idempotency-Key": "conflict-ask"},
    )
    assert asked.status_code == 200, asked.text
    answer_id = asked.json()["answer"]["answer_id"]
    client.post(f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"})
    issue_id = client.get("/v1/issues").json()[0]["issue_id"]
    with Client("http://testserver", transport=_asgi_transport(client)) as sdk:
        with pytest.raises(QAError) as excinfo:
            sdk.resolve_issue(issue_id, {"status": "resolved", "expected_revision": 99})
    assert excinfo.value.status == 409
    assert excinfo.value.code == "CONFLICT"
