import asyncio
import json
import sys

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from qa_client import Client
from qa_infrastructure.sqlite import SQLiteStore
from qa_mcp.server import create_server
from qa_service.app import create_app
from qa_service.settings import load_settings


@pytest.mark.parametrize("style", ["strict_evidence", "conversational"])
def test_compatible_chat_uses_published_knowledge_and_validated_sse(tmp_path, monkeypatch, style):
    monkeypatch.setenv("TEST_PROVIDER_KEY", "fake")
    asyncio.run(SQLiteStore(tmp_path / "qa.sqlite3").migrate("head"))
    settings = load_settings({
        "QA_MODE": "operational", "QA_DATA_DIR": str(tmp_path), "QA_OPENAI_PROFILE_ID": "desk",
        "QA_CHUNK_TARGET_TOKENS": "120", "QA_CHUNK_OVERLAP_TOKENS": "20",
        "QA_ANSWER_STYLE": style,
        "QA_EXTERNAL_PROVIDERS": json.dumps([{
            "target_id": "named", "endpoint": "https://example.test",
            "api_key_env": "TEST_PROVIDER_KEY", "stream": False,
        }]),
    })

    def provider(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "test"}]})
        payload = json.loads(request.content)
        schema = payload["response_format"]["json_schema"]["schema"]
        if "points" in schema["properties"]:
            prompt = payload["messages"][0]["content"]
            assert ("用连贯自然的句子回答" in prompt) == (style == "conversational")
        document = (
            {"selected": [1]} if "selected" in schema["properties"] else
            {"points": [{"text": "领取需要凭证。", "citation_ids": ["1"]}]}
        )
        return httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps(document)}}],
        })

    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/v1/kbs").is_success
        app.state.container.model_runtime.external_runtimes["named"]._transport = (
            httpx.MockTransport(provider)
        )
        assert client.post("/v1/models/discovery", json={"target_ids": []}).is_success
        model = client.get("/v1/models").json()["items"][0]
        profile = client.post("/v1/inference-profiles", json={
            "profile_id": "desk", "policy_default": "configured",
            "roles": {"generator": {name: model[name] for name in (
                "model_id", "exact_tag", "runtime_target_id", "identity_status",
            )}},
        })
        assert profile.is_success, profile.text
        kb = client.post("/v1/kbs", json={"name": "领取"}).json()["kb_id"]
        receipt = client.post(f"/v1/kbs/{kb}/documents", json={
            "kb_id": kb, "title": "领取", "text": "领取需要凭证。",
        })
        assert receipt.is_success, receipt.text
        assert [item["id"] for item in client.get("/v1/openai/models").json()["data"]] == [
            "kb:auto", f"kb:{kb}",
        ]
        messages = [{"role": "user", "content": "领取需要什么？"}]
        request = {"model": f"kb:{kb}", "messages": messages}
        normal = client.post("/v1/openai/chat/completions", json=request)
        assert normal.is_success, normal.text
        content = normal.json()["choices"][0]["message"]["content"]
        assert "领取需要凭证" in content and "/document" in content
        stream = client.post("/v1/openai/chat/completions", json=request | {"stream": True})
        assert stream.is_success and stream.text.strip().endswith("data: [DONE]")
        values = [
            json.loads(line[6:]) for line in stream.text.splitlines()
            if line.startswith("data: {")
        ]
        streamed = "".join(value["choices"][0]["delta"].get("content", "") for value in values)
        assert streamed.split("\n\n")[0] == content.split("\n\n")[0]
        assert values[-1]["choices"][0]["finish_reason"] == "stop"
        doc_id = receipt.json()["document_id"]
        revision = client.get(f"/v1/documents/{doc_id}").json()["revision"]["revision_id"]
        markdown = client.get(
            f"/v1/documents/{doc_id}/read", params={"revision_id": revision, "format": "markdown"},
        )
        assert markdown.headers["content-type"].startswith("text/markdown")
        assert "领取需要凭证" in markdown.text

        def local_transport(request):
            response = client.request(
                request.method, str(request.url), content=request.content, headers=request.headers
            )
            return httpx.Response(
                response.status_code, content=response.content, headers=response.headers,
            )

        server = create_server(
            lambda: Client("http://testserver", transport=httpx.MockTransport(local_transport)),
            profile_id="desk",
        )

        async def call_five_tools():
            bases = await server.call_tool("list_kbs", {})
            assert kb in str(bases)
            hits = await server.call_tool(
                "search_kb", {"query": "领取需要什么？", "kb_ids": [kb]},
            )
            assert "locator" in str(hits)
            _, answer = await server.call_tool(
                "ask_kb", {"question": "领取需要什么？", "kb_ids": [kb]},
            )
            assert answer["status"] == "completed"
            citation = await server.call_tool("read_citation", {
                "answer_id": answer["answer_id"],
                "citation_id": answer["citations"][0]["citation_id"],
            })
            assert "领取需要凭证" in str(citation)
            _, reading = await server.call_tool("read_document", {
                "kb_id": kb, "document_id": doc_id, "revision_id": revision,
            })
            assert "领取需要凭证" in reading["markdown"]

        asyncio.run(call_five_tools())


@pytest.mark.asyncio
async def test_mcp_stdio_exposes_five_tools():
    server = StdioServerParameters(command=sys.executable, args=["-m", "qa_mcp.server"])
    async with asyncio.timeout(15), stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            assert {tool.name for tool in (await session.list_tools()).tools} == {
                "list_kbs", "search_kb", "ask_kb", "read_citation", "read_document",
            }
