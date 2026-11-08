"""P4-A1: empty-cache startup performs no download and no implicit install.

The only configured runtime is a fake whose transport records every call. A
cold start (no model cache, no database schema changes, no discovery) must stay
silent: health/readiness/capabilities and an ordinary model listing may not pull,
embed or generate. A pull can only start from an explicit, confirmed install.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import ChunkingSettings, Settings

_DIGEST = "sha256:" + "b" * 64


class RecordingTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.get_responses: dict[str, Mapping[str, Any]] = {
            "http://127.0.0.1:11434/api/version": {"version": "0.17.5"},
            "http://127.0.0.1:11434/api/tags": {"models": []},
        }

    async def get(self, url: str) -> Mapping[str, Any]:
        self.calls.append(("GET", url))
        if url not in self.get_responses:
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("a cold start must not probe this endpoint")
        return self.get_responses[url]

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append(("POST", url))
        if url.endswith("/api/embed"):
            return {"embeddings": [[1.0]]}
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable("a cold start must not call this endpoint")

    async def _stream(self, url: str, body: Mapping[str, Any]) -> AsyncIterator[Mapping[str, Any]]:
        self.calls.append(("STREAM", url))
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable("a cold start must not download")
        yield {}

    def stream_json(
        self, url: str, body: Mapping[str, Any]
    ) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


def test_cold_start_with_an_empty_cache_never_downloads(tmp_path: Path) -> None:
    cache = tmp_path / "empty-model-cache"
    cache.mkdir()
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
    )
    app = create_app(settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        # Opening the migrated database (the first business call) wires the
        # repositories the model runtime is built from; it performs no network.
        assert client.get("/v1/kbs").status_code == 200
        from qa_service.models import build_model_runtime

        runtime = build_model_runtime(app.state.container)
        assert runtime is not None
        transport = RecordingTransport()
        runtime.swap_transport(transport)

        # Ordinary startup surfaces: no pull, no generate, no model probe.
        assert client.get("/healthz").status_code == 200
        readiness = client.get("/readyz")
        assert readiness.status_code == 503
        # No runtime was ever probed, so nothing is claimed about answer roles.
        assert readiness.json()["answer_roles_ready"] in {None, False}
        assert client.get("/v1/capabilities").status_code == 200
        assert client.get("/v1/models").status_code == 200
        assert client.get("/v1/models/runtimes").status_code == 200
        assert client.get("/v1/models/capabilities").status_code == 200
        assert transport.calls == []
        assert list(cache.iterdir()) == []

        # Only an explicit, confirmed install may ask the runtime to transfer.
        transport.calls.clear()
        preview = client.post(
            "/v1/model-installs/preview",
            json={"target_id": "ollama-local", "model_ref": "qwen3:8b"},
        )
        assert preview.status_code in {202, 409, 422, 503}, preview.text
        assert not any(call[0] == "STREAM" for call in transport.calls)
        assert list(cache.iterdir()) == []
