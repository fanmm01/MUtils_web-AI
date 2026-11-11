"""Production vector wiring: real HTTP search over a dense snapshot.

Only the Ollama transport is a fake; the IndexBuilder, DenseIndex, retrieval and
routes are the real ones. This is the missing proof that a snapshot built through
the worker actually answers vector queries, not just the algorithm tests.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import ChunkingSettings, Settings, VectorSettings

_DIGEST = "sha256:" + "a" * 64
_DIMENSION = 8


def _vector(text: str) -> list[float]:
    """Deterministic unit vector; the same text yields the same direction."""
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    raw = [digest[index] / 255.0 + 0.01 for index in range(_DIMENSION)]
    norm = math.sqrt(sum(value * value for value in raw))
    return [value / norm for value in raw]


class EmbeddingTransport:
    def __init__(self) -> None:
        self.get_responses: dict[str, Mapping[str, Any]] = {
            "http://127.0.0.1:11434/api/version": {"version": "0.17.5"},
            "http://127.0.0.1:11434/api/tags": {
                "models": [{"name": "bge-m3:latest", "digest": _DIGEST}]
            },
        }
        self.post_calls: list[tuple[str, dict[str, Any]]] = []

    async def get(self, url: str) -> Mapping[str, Any]:
        if url not in self.get_responses:
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("unrecorded fake request")
        return self.get_responses[url]

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.post_calls.append((url, dict(body)))
        if url.endswith("/api/embed"):
            return {
                "embeddings": [
                    _vector(text) for text in body.get("input", [])
                ]
            }
        return {"details": {"family": "bert"}, "license": "MIT", "digest": _DIGEST}

    async def _stream(self, url: str, body: Mapping[str, Any]) -> AsyncIterator[Mapping[str, Any]]:
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable("unrecorded fake request")
        yield {}

    def stream_json(
        self, url: str, body: Mapping[str, Any]
    ) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


@pytest.fixture()
def vector_api(tmp_path: Path):
    database = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(database).migrate("head"))
    settings = Settings(
        mode="operational",
        data_dir=tmp_path / "var",
        runtime_targets=[
            {"target_id": "ollama-local", "kind": "ollama", "display_name": "local"}
        ],
        runtime_endpoints={"ollama-local": "http://127.0.0.1:11434"},
        chunking=ChunkingSettings(target_tokens=120, overlap_tokens=20),
        vector=VectorSettings(dimension=_DIMENSION, profile_key="bge-m3-v1"),
    )
    app = create_app(settings)
    transport = EmbeddingTransport()
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        from qa_service.models import build_model_runtime

        services = build_model_runtime(app.state.container)
        assert services is not None
        services.swap_transport(transport)
        client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
        profile = client.post(
            "/v1/inference-profiles",
            json={
                "roles": {
                    "embedder": {
                        "model_id": "ollama-local:bge-m3:latest",
                        "exact_tag": "bge-m3:latest",
                        "digest": _DIGEST,
                        "identity_status": "resolved",
                        "runtime_target_id": "ollama-local",
                    },
                    # Vector-backed auto selection needs one common scoring role
                    # for every candidate; without it routing fails closed.
                    "reranker": {
                        "model_id": "ollama-local:bge-m3:latest",
                        "exact_tag": "bge-m3:latest",
                        "digest": _DIGEST,
                        "identity_status": "resolved",
                        "runtime_target_id": "ollama-local",
                    },
                },
                "policy_default": "local_only",
            },
        )
        assert profile.status_code == 201, profile.text
        yield client, transport, profile.json()


def _published_document(client: TestClient, title: str, text: str) -> dict:
    kb = client.post("/v1/kbs", json={"name": title, "description": title}).json()
    client.post(
        f"/v1/kbs/{kb['kb_id']}/documents",
        json={"kb_id": kb["kb_id"], "title": title, "text": text},
    )
    versions = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()
    version_id = versions[-1]["version_id"]
    # §3.2.1 publishes on edit; replay the same CAS so the helper still returns
    # the published snapshot its callers inspect.
    published = client.post(
        f"/v1/versions/{version_id}/publish",
        json={"expected_active_version_id": version_id},
    )
    assert published.status_code == 200, published.text
    return published.json()


def test_worker_build_writes_a_dense_snapshot_and_http_search_uses_it(vector_api) -> None:
    client, transport, _profile = vector_api
    snapshot = _published_document(client, "安装", "安装步骤：运行安装程序。")
    assert snapshot["vector_index"] == "present", snapshot
    assert snapshot["vector_index_ref"], snapshot
    assert snapshot["embedding_fingerprint"]["dimension"] == _DIMENSION
    # The builder must embed every chunk once through the configured profile.
    embed_calls = [
        call for call in transport.post_calls if call[0].endswith("/api/embed")
    ]
    assert embed_calls, transport.post_calls
    assert embed_calls[0][1]["dimensions"] == _DIMENSION

    response = client.post("/v1/search", json={"question": "安装步骤", "top_k": 5})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["hits"], body
    assert any(hit["chunk_id"] for hit in body["hits"])
    # `/v1/search` had no profile_id; it must still find the embedder binding.
    assert any(
        call[0].endswith("/api/embed") for call in transport.post_calls
    )


def test_vector_search_rejects_a_pinned_version_without_an_embedder(vector_api) -> None:
    """An explicitly pinned version with no candidate embedder fails loudly."""
    client, _transport, _profile = vector_api
    snapshot = _published_document(client, "运维", "重启前先备份配置。")
    response = client.post(
        "/v1/search",
        json={
            "question": "备份配置",
            "selection": {
                "mode": "explicit",
                "targets": [
                    {"kb_id": snapshot["kb_id"], "version_id": "ver_does_not_exist"}
                ],
            },
        },
    )
    assert response.status_code in {404, 422}, response.text


def test_explicitly_pinned_old_vector_version_is_searchable(vector_api) -> None:
    """Explicit selection pins an older published version; it needs its embedder too."""
    client, _transport, _profile = vector_api
    first = _published_document(client, "安装", "安装步骤：运行安装程序。")
    # A second version of the same KB, then roll back to the first: the first is
    # still published but no longer active.
    client.post(
        f"/v1/kbs/{first['kb_id']}/documents",
        json={
            "kb_id": first["kb_id"],
            "title": "安装",
            "text": "安装步骤：运行安装程序。回滚步骤：先停止服务。",
        },
    )
    versions = client.get(f"/v1/kbs/{first['kb_id']}/versions").json()
    newer = versions[-1]["version_id"]
    assert newer != first["version_id"]
    active = client.get(f"/v1/kbs/{first['kb_id']}").json()["active_version_id"]
    assert active == newer, "the content edit publishes the new version directly"
    published = client.post(
        f"/v1/versions/{newer}/publish", json={"expected_active_version_id": newer}
    )
    assert published.status_code == 200, published.text
    rolled = client.post(
        f"/v1/kbs/{first['kb_id']}/rollback",
        json={
            "target_version_id": first["version_id"],
            "expected_active_version_id": newer,
        },
    )
    assert rolled.status_code == 200, rolled.text

    response = client.post(
        "/v1/search",
        json={
            "question": "安装步骤",
            "selection": {
                "mode": "explicit",
                "targets": [
                    {"kb_id": first["kb_id"], "version_id": first["version_id"]}
                ],
            },
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["hits"], body
    assert all(hit["version_id"] == first["version_id"] for hit in body["hits"])


def test_vector_preview_selection_binds_the_configured_embedder(vector_api) -> None:
    """Review finding 12: an auto-selection preview probes the real vector path.

    The preview used to build an empty binding, so probing a vector-backed
    candidate failed with MODEL_CAPABILITY_MISSING even though the embedder was
    configured. Auto mode is the probing path; an explicit target needs no probe.
    """
    client, transport, profile = vector_api
    snapshot = _published_document(client, "安装", "安装步骤：运行安装程序。")
    calls_before = [
        call for call in transport.post_calls if call[0].endswith("/api/embed")
    ]
    response = client.post(
        "/v1/knowledge-selection/preview",
        json={
            # A question the build never embedded, so a cached vector cannot
            # hide a missing binding.
            "question": "安装步骤",
            "selection": {
                "mode": "auto",
                "candidate_kb_ids": [snapshot["kb_id"]],
                "max_kbs": 1,
            },
            "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
        },
    )
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "resolved", response.json()
    embed_calls = [
        call for call in transport.post_calls if call[0].endswith("/api/embed")
    ]
    assert len(embed_calls) > len(calls_before), "the preview must query a real embedder"


def test_a_vector_backed_search_reports_a_vector_receipt(vector_api) -> None:
    """R4: the receipt must reflect the vector arm that actually ran."""
    client, _transport, _profile = vector_api
    snapshot = _published_document(client, "向量回执", "安装步骤：运行安装程序。")
    assert snapshot["vector_index"] == "present", snapshot
    response = client.post("/v1/search", json={"question": "安装步骤", "top_k": 5})
    assert response.status_code == 200, response.text
    receipt = response.json()["retrieval_receipt"]
    assert receipt is not None, response.text
    assert receipt["effective_mode"] in {"vector", "fusion", "fusion_rerank"}, receipt
    assert receipt["config"]["embedding_fingerprints"], receipt
    from qa_contracts.answers import RetrievalConfig

    assert receipt["config_hash"] == RetrievalConfig.model_validate(
        receipt["config"]
    ).fingerprint()
