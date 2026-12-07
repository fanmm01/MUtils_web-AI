import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from scripts import run

from qa_contracts.answers import GenerationRequest
from qa_contracts.errors import ProviderUnavailable
from qa_contracts.models import (
    ExecutionLocation,
    InferencePolicy,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_infrastructure.openai_compatible import OpenAICompatibleRuntime
from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import load_settings


@pytest.mark.parametrize("preset", list(run.PERSONAL_PRESETS))
def test_init_updates_owned_keys_without_erasing_other_settings(tmp_path, monkeypatch, preset):
    monkeypatch.setattr(run, "ROOT", tmp_path)
    monkeypatch.setattr(run, "probe_ollama", lambda _: None)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "must-not-be-written")
    args = run.build_parser().parse_args(["init", "--preset", preset])
    path = tmp_path / ".env"
    path.write_text("# mine\nQA_PORT=9001\n", encoding="utf-8")
    assert run.cmd_init(args) == 1
    args.force = True
    assert run.cmd_init(args) == 0
    settings = run.read_dotenv(path)
    assert settings["QA_MODE"] == "operational"
    assert int(settings["QA_CHUNK_TARGET_TOKENS"]) == run.PERSONAL_PRESETS[preset][0]
    assert settings["QA_PORT"] == "9001"
    assert "must-not-be-written" not in path.read_text(encoding="utf-8")
    assert load_settings(settings).external_providers[0].api_prefix == ""


def test_named_and_legacy_providers_coexist_and_reject_duplicate_targets():
    entry = run.DEEPSEEK_PROVIDER
    settings = load_settings({
        "QA_EXTERNAL_PROVIDERS": json.dumps([entry]),
        "QA_EXTERNAL_MODEL_ENDPOINT": "https://legacy.example/v1",
    })
    assert settings.external_target.target_id == "openai-compatible"
    assert settings.external_providers[0].target_id == "deepseek"
    with pytest.raises(ValueError, match="duplicate runtime target_id"):
        load_settings({"QA_EXTERNAL_PROVIDERS": json.dumps([entry, entry])})


def test_webui_does_not_capture_api_routes():
    with TestClient(create_app(load_settings({"QA_SERVE_WEBUI": "true"}))) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/v1/no-such-route").status_code == 404
        assert client.get("/assets/no-such-asset").status_code == 404


@pytest.mark.asyncio
async def test_provider_uses_deployment_revision_and_handles_both_output_shapes(monkeypatch):
    monkeypatch.setenv("PROVIDER_KEY", "test")
    malformed = False

    async def send(request):
        assert request.url.path in {"/embeddings", "/chat/completions"}
        if request.url.path == "/chat/completions":
            assert json.loads(request.content)["thinking"]["type"] == "disabled"
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "final", "reasoning_content": "hidden"}}],
            })
        return httpx.Response(200, json={
            "data": [
                {"index": 1, "embedding": [2.0]},
                {"index": 0, "embedding": ["NaN"] if malformed else [1.0]},
            ],
        })

    runtime = OpenAICompatibleRuntime(
        endpoint="https://example.test", target_id="named", api_prefix="",
        api_key_env="PROVIDER_KEY", thinking=False, streaming=False,
        embedding_revisions={"test": "v1"}, transport=httpx.MockTransport(send),
    )
    ref = runtime.model_ref("test")
    identity = ModelIdentity(
        model_id=ref.model_id, exact_tag=ref.exact_tag,
        runtime_target_id=ref.runtime_target_id, deployment_revision=ref.deployment_revision,
    )
    binding = RoleBinding(
        role=ModelRole.GENERATOR, identity=identity, runtime_target_id="named",
        policy=InferencePolicy.CONFIGURED, location=ExecutionLocation.CONFIGURED_REMOTE,
    )
    try:
        request = GenerationRequest(
            generation_id="g", answer_id="a", session_id="s", scope_revision=0,
            inference_revision=0, binding_id="b", question="test", prompt="JSON test",
        )
        assert [fragment.text async for fragment in runtime.stream(request, binding)] == ["final"]
        binding = binding.model_copy(update={"role": ModelRole.EMBEDDER})
        assert await runtime.embed("test", ["a", "b"], binding, dimensions=1) == [[1.0], [2.0]]
        malformed = True
        with pytest.raises(ProviderUnavailable):
            await runtime.embed("test", ["a", "b"], binding, dimensions=1)
    finally:
        await runtime.close()


@pytest.mark.parametrize("cloud", [True, False])
def test_named_generator_with_cloud_or_local_vector_build(tmp_path, monkeypatch, cloud):
    monkeypatch.setenv("PROVIDER_KEY", "example")
    providers = [{
        "target_id": "chat", "endpoint": "https://chat.example", "api_key_env": "PROVIDER_KEY",
        "api_prefix": "", "response_format": "json_object", "stream": False,
    }]
    if cloud:
        providers.append({
            "target_id": "cloud", "endpoint": "https://embed.example",
            "api_key_env": "PROVIDER_KEY", "embedding_revisions": {"encode": "2026-08-a"},
        })
    env = {
        "QA_MODE": "operational", "QA_DATA_DIR": str(tmp_path),
        "QA_CHUNK_TARGET_TOKENS": "120", "QA_CHUNK_OVERLAP_TOKENS": "20",
        "QA_VECTOR_PROFILE_ID": "hybrid", "QA_VECTOR_DIMENSION": "2",
        "QA_EXTERNAL_PROVIDERS": json.dumps(providers),
    }
    if not cloud:
        env["QA_RUNTIME_TARGETS"] = '[{"target_id":"local","kind":"ollama"}]'
        env["QA_RUNTIME_ENDPOINTS"] = '{"local":"http://127.0.0.1:11434"}'
    asyncio.run(SQLiteStore(tmp_path / "qa.sqlite3").migrate("head"))
    app = create_app(load_settings(env))
    embedding_inputs = []

    def remote(request):
        host, path = request.url.host, request.url.path
        if path.endswith("/models"):
            return httpx.Response(200, json={"data": [{
                "id": "encode" if host == "embed.example" else "generate",
            }]})
        payload = json.loads(request.content)
        if path.endswith("/embeddings"):
            embedding_inputs.extend(payload["input"])
            return httpx.Response(200, json={"data": [
                {"index": index, "embedding": [1.0, 0.25]}
                for index in range(len(payload["input"]))
            ]})
        assert host == "chat.example"
        value = (
            {"selected": [1]} if "selected" in payload["messages"][0]["content"] else
            {"points": [{"text": "Alpha requires a receipt.", "citation_ids": ["1"]}]}
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(value)}}]})

    class Local:
        async def get(self, url):
            if url.endswith("/api/version"):
                return {"version": "0.17.5"}
            return {"models": [{"name": "encode:latest", "digest": "sha256:" + "a" * 64}]}

        async def post_json(self, url, body):
            embedding_inputs.extend(body["input"])
            return {"embeddings": [[1.0, 0.25] for _ in body["input"]]}

    with TestClient(app) as client:
        assert client.get("/v1/kbs").is_success
        service = app.state.container.model_runtime
        for adapter in service.external_runtimes.values():
            adapter._transport = httpx.MockTransport(remote)
        if not cloud:
            service.swap_transport(Local())
        assert client.post("/v1/models/discovery", json={"target_ids": []}).is_success
        catalog = client.get("/v1/models").json()["items"]
        models = {item["runtime_target_id"]: item for item in catalog}

        def identity(model):
            return {key: model[key] for key in (
                "model_id", "runtime_target_id", "exact_tag", "identity_status",
                "digest", "deployment_revision",
            ) if key in model}

        response = client.post("/v1/inference-profiles", json={
            "profile_id": "hybrid", "policy_default": "configured",
            "roles": {
                "generator": identity(models["chat"]),
                "embedder": identity(models["cloud" if cloud else "local"]),
            },
        })
        assert response.is_success, response.text
        kb = client.post("/v1/kbs", json={"name": "Alpha policy"}).json()["kb_id"]
        receipt = client.post(f"/v1/kbs/{kb}/documents", json={
            "kb_id": kb, "title": "Alpha", "text": "Alpha requires a receipt.",
        })
        assert receipt.is_success, receipt.text
        snapshot = client.get(f"/v1/versions/{receipt.json()['version_id']}").json()
        assert snapshot["vector_index"] == "present"
        question = {
            "question": "What does Alpha require?",
            "inference": {"profile_id": "hybrid", "policy": "configured"},
        }
        search = client.post("/v1/search", json=question)
        assert search.is_success, search.text
        assert "dense" in search.json()["hits"][0]["retrieval_sources"]
        disallowed = question | {"inference": {"profile_id": "hybrid", "policy": "local_only"}}
        before = len(embedding_inputs)
        assert client.post("/v1/search", json=disallowed).status_code == 403
        assert len(embedding_inputs) == before
        answer = client.post("/v1/ask", json=question).json()["answer"]
        assert answer["status"] == "completed"
        assert answer["citations"]
        assert answer["source_evidence"][0]["retrieval_score"] is not None
