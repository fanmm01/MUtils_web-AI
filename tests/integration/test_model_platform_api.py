"""A1 model platform API tests over a migrated temporary database.

The Ollama transport is replaced by a recording fake: no network, no live
runtime, no downloads. These tests verify the route wiring, persistence and
permission boundaries, complementing the adapter-level fake protocol tests.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import ChunkingSettings, Settings

_DIGEST_A = "sha256:" + "a" * 64


class FakeTransport:
    def __init__(self) -> None:
        self.get_responses: dict[str, Mapping[str, Any]] = {}
        self.get_calls: list[str] = []

    async def get(self, url: str) -> Mapping[str, Any]:
        self.get_calls.append(url)
        if url not in self.get_responses:
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("unrecorded fake request")
        return self.get_responses[url]

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.post_calls = getattr(self, "post_calls", [])
        self.post_calls.append((url, dict(body)))
        if hasattr(self, "post_responses") and url in self.post_responses:
            return self.post_responses[url]
        if url.endswith("/api/embed"):
            return {"embeddings": [[1.0]]}
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable("unrecorded fake request")

    async def _stream(self, url: str, body: Mapping[str, Any]):
        self.stream_calls = getattr(self, "stream_calls", [])
        self.stream_calls.append((url, dict(body)))
        responses = getattr(self, "stream_responses", {})
        if url in responses:
            for item in responses[url]:
                yield item
            return
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable("unrecorded fake request")

    def stream_json(self, url: str, body: Mapping[str, Any]) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


@pytest.fixture()
def model_api(tmp_path: Path):
    database = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(database).migrate("head"))
    settings = Settings(
        mode="operational",
        organized_answers=False,  # Legacy response/audit fixture; new protocol has separate tests.
        data_dir=tmp_path / "var",
        runtime_targets=[
            {
                "target_id": "ollama-local",
                "kind": "ollama",
                "display_name": "local",
            }
        ],
        runtime_endpoints={"ollama-local": "http://127.0.0.1:11434"},
        chunking=ChunkingSettings(target_tokens=120, overlap_tokens=20),
    )
    app = create_app(settings)
    transport = FakeTransport()
    with TestClient(app, raise_server_exceptions=False) as client:
        # The client's event loop owns the lazily opened store; swap the fake
        # transport through the same loop via a request-scoped route below.
        # Any business request lazily opens the store on the client's event loop;
        # afterwards the cached model service shares that store.
        warmup = client.get("/v1/kbs")
        assert warmup.status_code == 200
        container = app.state.container
        from qa_service.models import build_model_runtime

        services = build_model_runtime(container)
        assert services is not None
        services.swap_transport(transport)
        yield client, transport, settings


async def _services(app):
    from qa_service.business import services

    return await services(app.state.container)


def test_discovery_persists_runtimes_and_models(model_api) -> None:
    client, transport, _settings = model_api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A, "size": 5225388164}]
    }
    report = client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    assert report.status_code == 202, report.text
    body = report.json()
    assert body["runtimes"][0]["running"] == "present"
    assert body["runtimes"][0]["version"] == "0.17.5"

    # A model list persists across requests; ordinary listing does not re-probe.
    listed = client.get("/v1/models", params={"runtime_target_id": "ollama-local"})
    assert listed.status_code == 200, listed.text
    models = listed.json()["items"]
    assert [model["exact_tag"] for model in models] == ["qwen3:8b"]

    runtimes = client.get("/v1/models/runtimes")
    assert runtimes.status_code == 200
    assert runtimes.json()[0]["target_id"] == "ollama-local"

    fetched = client.get(f"/v1/models/{models[0]['model_id']}")
    assert fetched.status_code == 200
    assert fetched.json()["digest"] == _DIGEST_A

    # Unallowlisted target is rejected by the frozen boundary check.
    denied = client.post("/v1/models/discovery", json={"target_ids": ["not-a-target"]})
    assert denied.status_code == 422
    assert denied.json()["error"]["code"] == "VALIDATION_FAILED"


def test_repeated_confirm_for_same_target_reuses_the_active_install(model_api) -> None:
    client, transport, _settings = model_api
    transport.post_responses = {
        "http://127.0.0.1:11434/api/show": {
            "details": {"family": "bert"},
            "license": "MIT",
            "digest": _DIGEST_A,
        }
    }
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A}]
    }
    previews = [
        client.post(
            "/v1/model-installs/preview",
            json={"target_id": "ollama-local", "model_ref": "bge-m3:latest"},
        ).json()
        for _ in range(2)
    ]
    first = client.post(
        "/v1/model-installs",
        json={
            "preview_id": previews[0]["preview_id"],
            "preview_hash": previews[0]["preview_hash"],
            "confirmed": True,
        },
        headers={"Idempotency-Key": "dedupe-1"},
    )
    assert first.status_code == 202, first.text
    second = client.post(
        "/v1/model-installs",
        json={
            "preview_id": previews[1]["preview_id"],
            "preview_hash": previews[1]["preview_hash"],
            "confirmed": True,
        },
        headers={"Idempotency-Key": "dedupe-2"},
    )
    assert second.status_code == 202, second.text
    # Both previews were valid, but only one transfer may be active per target/model.
    assert second.json()["job_id"] == first.json()["job_id"]


def test_discovery_reports_absent_without_503_and_saves_nothing(model_api) -> None:
    """An unreachable runtime is a valid observation, not an API failure."""
    client, _transport, _settings = model_api
    report = client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    assert report.status_code == 202, report.text
    runtime = report.json()["runtimes"][0]
    assert runtime["running"] == "absent"
    assert runtime["version"] is None
    # No catalog is invented for a runtime that never answered.
    assert client.get("/v1/models").json()["items"] == []


def test_install_confirmation_idempotency_key_replays_and_rejects_reuse(model_api) -> None:
    client, transport, _settings = model_api
    transport.post_responses = {
        "http://127.0.0.1:11434/api/show": {
            "details": {"family": "bert"},
            "license": "MIT",
            "digest": _DIGEST_A,
        }
    }
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A}]
    }
    preview = client.post(
        "/v1/model-installs/preview",
        json={"target_id": "ollama-local", "model_ref": "bge-m3:latest"},
    ).json()
    body = {
        "preview_id": preview["preview_id"],
        "preview_hash": preview["preview_hash"],
        "confirmed": True,
    }
    first = client.post(
        "/v1/model-installs", json=body, headers={"Idempotency-Key": "same-key"}
    )
    assert first.status_code == 202, first.text
    replay = client.post(
        "/v1/model-installs", json=body, headers={"Idempotency-Key": "same-key"}
    )
    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == first.json()["job_id"]

    other = client.post(
        "/v1/model-installs/preview",
        json={"target_id": "ollama-local", "model_ref": "qwen3:8b"},
    ).json()
    reused = client.post(
        "/v1/model-installs",
        json={
            "preview_id": other["preview_id"],
            "preview_hash": other["preview_hash"],
            "confirmed": True,
        },
        headers={"Idempotency-Key": "same-key"},
    )
    assert reused.status_code == 409
    assert reused.json()["error"]["code"] == "CONFLICT"


def test_expired_install_preview_cannot_be_confirmed(model_api) -> None:
    import asyncio
    import json as _json
    from datetime import timedelta

    from qa_contracts.base import utc_now
    from qa_contracts.models import InstallPreview

    client, transport, _settings = model_api
    transport.post_responses = {
        "http://127.0.0.1:11434/api/show": {
            "details": {"family": "bert"},
            "license": "MIT",
            "digest": _DIGEST_A,
        }
    }
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A}]
    }
    preview = client.post(
        "/v1/model-installs/preview",
        json={"target_id": "ollama-local", "model_ref": "bge-m3:latest"},
    ).json()

    # Age the stored preview instead of waiting fifteen minutes.
    store = client.app.state.container.store
    row = asyncio.run(
        store.fetchone(
            "SELECT preview FROM install_previews WHERE preview_id = ?",
            (preview["preview_id"],),
        )
    )
    expired = InstallPreview.model_validate_json(row["preview"]).model_copy(
        update={
            "created_at": utc_now() - timedelta(minutes=30),
            "expires_at": utc_now() - timedelta(minutes=15),
        }
    )
    asyncio.run(
        store.execute(
            "UPDATE install_previews SET preview = ? WHERE preview_id = ?",
            (_json.dumps(expired.model_dump(mode="json")), preview["preview_id"]),
        )
    )
    confirmed = client.post(
        "/v1/model-installs",
        json={
            "preview_id": preview["preview_id"],
            "preview_hash": preview["preview_hash"],
            "confirmed": True,
        },
        headers={"Idempotency-Key": "expired-1"},
    )
    assert confirmed.status_code == 409
    assert confirmed.json()["error"]["code"] == "CONFLICT"


def test_orphaned_verification_job_is_recovered_by_the_worker(model_api) -> None:
    import asyncio

    from qa_contracts.operations import JobCommand, JobKind

    client, transport, _settings = model_api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    model_id = client.get("/v1/models").json()["items"][0]["model_id"]

    jobs = client.app.state.container.jobs
    orphan = asyncio.run(
        jobs.enqueue(
            JobCommand(
                kind=JobKind.MODEL_VERIFY,
                payload={"model_id": model_id, "roles": ["embedder"]},
                idempotency_key="orphan-verify",
            ),
            "orphan-verify-job",
        )
    )
    from qa_service.worker import run_once

    assert asyncio.run(run_once(client.app.state.container)) == orphan.job_id
    final = client.get(f"/v1/jobs/{orphan.job_id}").json()
    assert final["state"] == "succeeded", final
    assert transport.post_calls[-1][0].endswith("/api/embed")


def test_capabilities_reflect_observed_runtime_and_install_support(model_api) -> None:
    client, transport, _settings = model_api
    before = client.get("/v1/models/capabilities").json()
    assert before["runtimes"][0]["verified_versions"] == []
    assert before["runtimes"][0]["supports_install"] == "present"

    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {"models": []}
    discovered = client.post(
        "/v1/models/discovery", json={"target_ids": ["ollama-local"]}
    )
    assert discovered.status_code == 202, discovered.text

    after = client.get("/v1/models/capabilities").json()
    runtime = after["runtimes"][0]
    assert runtime["verified_versions"] == ["0.17.5"]
    # Transfer is wired; cancellation stays outcome_unknown and resume now
    # re-issues the content-addressed pull, so it is genuinely supported.
    assert runtime["supports_cancel"] == "unknown"
    assert runtime["supports_resume"] == "present"


def test_profiles_are_immutable_revisions_with_cas(model_api) -> None:
    client, _transport, _settings = model_api
    created = client.post(
        "/v1/inference-profiles",
        json={
            "roles": {
                "generator": {
                    "model_id": "ollama-local:qwen3:8b",
                    "exact_tag": "qwen3:8b",
                    "digest": _DIGEST_A,
                    "identity_status": "resolved",
                    "runtime_target_id": "ollama-local",
                }
            },
            "policy_default": "local_only",
        },
    )
    assert created.status_code == 201, created.text
    profile = created.json()
    assert profile["revision"]

    # Editing requires the current revision and appends a new one.
    updated = client.put(
        f"/v1/inference-profiles/{profile['profile_id']}",
        json={
            "expected_revision": profile["revision"],
            "roles": profile["roles"],
            "policy_default": "local_only",
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["revision"] != profile["revision"]

    # A stale revision is a conflict, never an overwrite.
    stale = client.put(
        f"/v1/inference-profiles/{profile['profile_id']}",
        json={
            "expected_revision": profile["revision"],
            "roles": profile["roles"],
            "policy_default": "local_only",
        },
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "CONFLICT"

    listed = client.get("/v1/inference-profiles")
    assert listed.status_code == 200
    assert [item["profile_id"] for item in listed.json()["items"]] == [
        profile["profile_id"]
    ]

    latest = client.get(f"/v1/inference-profiles/{profile['profile_id']}")
    assert latest.status_code == 200
    assert latest.json()["revision"] == updated.json()["revision"]

    # Disabling requires the exact revision and hides the profile.
    disabled = client.post(
        f"/v1/inference-profiles/{profile['profile_id']}/disable",
        json={"expected_revision": updated.json()["revision"]},
    )
    assert disabled.status_code == 200, disabled.text
    missing = client.get(f"/v1/inference-profiles/{profile['profile_id']}")
    assert missing.status_code == 404


def test_install_preview_is_read_only_and_persisted(model_api) -> None:
    client, transport, _settings = model_api
    transport.post_responses = {
        "http://127.0.0.1:11434/api/show": {
            "details": {"family": "bert"},
            "license": "MIT",
            "digest": _DIGEST_A,
        }
    }
    preview = client.post(
        "/v1/model-installs/preview",
        json={"target_id": "ollama-local", "model_ref": "bge-m3:latest"},
    )
    assert preview.status_code == 202, preview.text
    body = preview.json()
    assert body["identity_status"] == "resolved"
    assert body["preview_hash"]
    assert transport.post_calls[-1][0].endswith("/api/show")


def test_verification_route_checks_roles_and_updates_model(model_api) -> None:
    client, transport, _settings = model_api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A, "size": 1234}]
    }
    discovered = client.post(
        "/v1/models/discovery", json={"target_ids": ["ollama-local"]}
    )
    assert discovered.status_code == 202, discovered.text
    models = client.get("/v1/models").json()["items"]
    model_id = models[0]["model_id"]

    verified = client.post(
        f"/v1/models/{model_id}/verifications",
        json={"roles": ["embedder"]},
        headers={"Idempotency-Key": "verify-1"},
    )
    assert verified.status_code == 202, verified.text
    assert verified.json()["state"] == "succeeded"
    assert transport.post_calls and transport.post_calls[-1][0].endswith("/api/embed")


def test_install_confirm_requires_matching_persisted_preview(model_api) -> None:
    client, transport, _settings = model_api
    transport.post_responses = {
        "http://127.0.0.1:11434/api/show": {
            "details": {"family": "bert"},
            "license": "MIT",
            "digest": _DIGEST_A,
        }
    }
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A}]
    }
    preview = client.post(
        "/v1/model-installs/preview",
        json={"target_id": "ollama-local", "model_ref": "bge-m3:latest"},
    ).json()
    confirmed = client.post(
        "/v1/model-installs",
        json={
            "preview_id": preview["preview_id"],
            "preview_hash": preview["preview_hash"],
            "confirmed": True,
        },
        headers={"Idempotency-Key": "install-1"},
    )
    assert confirmed.status_code == 202, confirmed.text
    job = confirmed.json()
    assert job["kind"] == "model_install"
    assert job["state"] == "queued"
    assert job["job_id"]


def test_ask_runs_configured_profile_and_audits_model_call(model_api) -> None:
    import json as _json

    client, transport, _settings = model_api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})

    kb = client.post("/v1/kbs", json={"name": "产品", "description": "安装"}).json()
    client.post(
        f"/v1/kbs/{kb['kb_id']}/documents",
        json={"kb_id": kb["kb_id"], "title": "安装", "text": "安装步骤：运行安装程序。"},
    )
    versions = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()
    version_id = versions[-1]["version_id"]
    # §3.2.1: the document edit already published; the CAS replay is a no-op.
    published = client.post(
        f"/v1/versions/{version_id}/publish",
        json={"expected_active_version_id": version_id},
    )
    assert published.status_code == 200, published.text
    strict = TestClient(client.app, raise_server_exceptions=True)
    search = strict.post("/v1/search", json={"question": "安装步骤", "top_k": 5})
    assert search.status_code == 200, search.text
    hits = search.json()["hits"]
    assert hits
    chunk_id = hits[0]["chunk_id"]

    profile = client.post(
        "/v1/inference-profiles",
        json={
            "roles": {
                "generator": {
                    "model_id": "ollama-local:qwen3:8b",
                    "exact_tag": "qwen3:8b",
                    "digest": _DIGEST_A,
                    "identity_status": "resolved",
                    "runtime_target_id": "ollama-local",
                },
                "support_checker": {
                    "model_id": "ollama-local:qwen3:8b",
                    "exact_tag": "qwen3:8b",
                    "digest": _DIGEST_A,
                    "identity_status": "resolved",
                    "runtime_target_id": "ollama-local",
                },
                "token_counter": {
                    "model_id": "ollama-local:qwen3:8b",
                    "exact_tag": "qwen3:8b",
                    "digest": _DIGEST_A,
                    "identity_status": "resolved",
                    "runtime_target_id": "ollama-local",
                },
            },
            "policy_default": "local_only",
        },
    ).json()
    sentence = _json.dumps({"text": "运行安装程序。", "citation_ids": [chunk_id]})
    transport.stream_responses = {}
    transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
        {"response": sentence + "\n", "done": True}
    ]
    answer = strict.post(
        "/v1/ask",
        json={
            "question": "安装步骤",
            "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
        },
        headers={"Idempotency-Key": "ask-1"},
    )
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["answer"] is not None
    assert body["answer"]["status"] == "completed", body
    assert body["answer"]["citations"][0]["chunk_id"] == chunk_id

    container = client.app.state.container
    calls = asyncio.run(
        container.model_call_repository._store.fetchall(
            "SELECT role, state FROM model_calls WHERE owner_id = ?",
            (body["answer"]["answer_id"],),
        )
    )
    assert [(row["role"], row["state"]) for row in calls] == [("generator", "ok")]

    replay = client.post(
        "/v1/ask",
        json={
            "question": "安装步骤",
            "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
        },
        headers={"Idempotency-Key": "ask-1"},
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["answer"]["answer_id"] == body["answer"]["answer_id"]


def test_model_install_worker_follows_pull_and_reconfirms_identity(model_api) -> None:
    client, transport, _settings = model_api
    transport.post_responses = {
        "http://127.0.0.1:11434/api/show": {
            "details": {"family": "bert"},
            "license": "MIT",
            "digest": _DIGEST_A,
        }
    }
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A}]
    }
    transport.stream_responses = {}
    transport.stream_responses["http://127.0.0.1:11434/api/pull"] = [
        {"status": "pulling", "total": 100, "completed": 50},
        {"status": "success", "total": 100, "completed": 100},
    ]
    preview = client.post(
        "/v1/model-installs/preview",
        json={"target_id": "ollama-local", "model_ref": "bge-m3:latest"},
    ).json()
    confirmed = client.post(
        "/v1/model-installs",
        json={
            "preview_id": preview["preview_id"],
            "preview_hash": preview["preview_hash"],
            "confirmed": True,
        },
        headers={"Idempotency-Key": "install-worker"},
    ).json()

    from qa_service.worker import run_once

    job_id = asyncio.run(run_once(client.app.state.container))
    assert job_id == confirmed["job_id"]
    final = client.get(f"/v1/jobs/{job_id}").json()
    assert final["state"] == "succeeded", final
    models = client.get("/v1/models").json()["items"]
    assert any(item["exact_tag"] == "bge-m3:latest" for item in models)


def test_install_and_verification_routes_stay_disabled(model_api) -> None:
    client, _transport, _settings = model_api
    preview = client.post(
        "/v1/model-installs/preview",
        json={"target_id": "ollama-local", "model_ref": "qwen3:8b"},
    )
    assert preview.status_code == 503
    assert preview.json()["error"]["code"] == "PROVIDER_UNAVAILABLE"

    confirmed = client.post(
        "/v1/model-installs",
        json={"preview_id": "p1", "preview_hash": "h", "confirmed": True},
        headers={"Idempotency-Key": "k1"},
    )
    assert confirmed.status_code == 404
    assert confirmed.json()["error"]["code"] == "NOT_FOUND"


def test_discovery_requires_management_permission(model_api) -> None:
    client, transport, _settings = model_api
    from qa_contracts.models import AccessScope
    from qa_service.deps import scaffold_scope

    app = client.app

    def viewer_scope() -> AccessScope:
        return AccessScope(principal_id="viewer", can_manage_models=False)

    app.dependency_overrides[scaffold_scope] = viewer_scope
    try:
        denied = client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    finally:
        app.dependency_overrides.clear()
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "PERMISSION_DENIED"
    assert transport.get_calls == []


def test_install_cancel_is_unknown_when_runtime_cannot_confirm(model_api) -> None:
    """Cancel asks the runtime, and an unconfirmed stop is never claimed."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from qa_contracts.models import TransferHandle
    from qa_contracts.operations import JobCommand, JobKind, JobState
    from qa_service.worker import _cancel_install

    client, _transport, _settings = model_api
    jobs = client.app.state.container.jobs
    asyncio.run(
        jobs.enqueue(
            JobCommand(
                kind=JobKind.MODEL_INSTALL,
                payload={
                    "target_id": "ollama-local",
                    "model_ref": "bge-m3:latest",
                    "preview_id": "p",
                    "handle_id": "h",
                },
            ),
            "install-cancel",
        )
    )
    claimed = asyncio.run(
        jobs.claim(
            JobKind.MODEL_INSTALL.value,
            "worker-a",
            datetime.now(UTC) + timedelta(seconds=60),
        )
    )
    assert claimed is not None
    requested = client.post("/v1/jobs/install-cancel/cancel")
    assert requested.status_code == 200, requested.text
    assert requested.json()["state"] == "cancel_requested"

    from qa_service.models import build_model_runtime

    models = build_model_runtime(client.app.state.container)
    handle = TransferHandle(
        handle_id="h", target_id="ollama-local", model_ref="bge-m3:latest"
    )
    asyncio.run(_cancel_install(jobs, claimed, models, handle))

    job = asyncio.run(jobs.get("install-cancel"))
    assert job.state == JobState.OUTCOME_UNKNOWN, job
    events = asyncio.run(jobs.read_events("install-cancel", 0, 10))
    names = [getattr(event.event, "value", event.event) for event in events]
    assert names[-1] == "job.outcome_unknown"
    assert events[-1].diagnostic


def test_install_job_recovery_is_unknown_not_fake_cancel(model_api) -> None:
    """A worker that dies mid-transfer cannot prove the pull stopped."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from qa_contracts.operations import JobCommand, JobKind, JobState

    client, _transport, _settings = model_api
    jobs = client.app.state.container.jobs
    asyncio.run(
        jobs.enqueue(
            JobCommand(
                kind=JobKind.MODEL_INSTALL,
                payload={
                    "target_id": "ollama-local",
                    "model_ref": "bge-m3:latest",
                    "preview_id": "p",
                    "handle_id": "h",
                },
            ),
            "install-recover",
        )
    )
    # Lease already expired: the worker is gone.
    claimed = asyncio.run(
        jobs.claim(
            JobKind.MODEL_INSTALL.value,
            "worker-a",
            datetime.now(UTC) - timedelta(seconds=1),
        )
    )
    assert claimed is not None
    asyncio.run(jobs.recover(datetime.now(UTC)))
    job = asyncio.run(jobs.get("install-recover"))
    assert job.state == JobState.OUTCOME_UNKNOWN
    events = asyncio.run(jobs.read_events("install-recover", 0, 10))
    assert events[-1].event == "job.outcome_unknown"


def test_readyz_requires_a_verified_generator_not_just_a_running_runtime(model_api) -> None:
    client, transport, _settings = model_api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})

    before = client.get("/readyz")
    assert before.status_code == 503
    body = before.json()
    assert body["management_api_ready"] is True
    assert body["retrieval_roles_ready"] is True
    # A runtime is running, but no generator role has been verified yet.
    assert body["answer_roles_ready"] is False

    model_id = client.get("/v1/models").json()["items"][0]["model_id"]
    transport.stream_responses = {
        "http://127.0.0.1:11434/api/generate": [{"response": "OK", "done": True}]
    }
    verified = client.post(
        f"/v1/models/{model_id}/verifications",
        json={"roles": ["generator"]},
        headers={"Idempotency-Key": "ready-verify"},
    )
    assert verified.status_code == 202, verified.text

    after = client.get("/readyz")
    # The route is declared with status_code=503 and returns the body's ``ready``
    # flag; readiness is successful only when all three probes pass.
    assert after.json()["answer_roles_ready"] is True, after.text
    assert after.json()["ready"] is True, after.text


def _unknown_install(client, payload: dict) -> str:
    """Create an install job and force it into outcome_unknown (worker died)."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from qa_contracts.operations import JobCommand, JobKind

    jobs = client.app.state.container.jobs
    asyncio.run(
        jobs.enqueue(JobCommand(kind=JobKind.MODEL_INSTALL, payload=payload), "u-job")
    )
    asyncio.run(
        jobs.claim(
            JobKind.MODEL_INSTALL.value,
            "dead-worker",
            datetime.now(UTC) - timedelta(seconds=1),
        )
    )
    asyncio.run(jobs.recover(datetime.now(UTC)))
    assert asyncio.run(jobs.get("u-job")).state.value == "outcome_unknown"
    return "u-job"


def test_resume_marks_completed_when_the_model_is_already_present(model_api) -> None:
    """Reconcile uses the runtime catalog: presence proves the pull finished."""

    client, transport, _settings = model_api
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A, "size": 1234}]
    }
    job_id = _unknown_install(
        client,
        {
            "preview_id": "p1",
            "target_id": "ollama-local",
            "model_ref": "bge-m3:latest",
            "handle_id": "h1",
        },
    )
    resumed = client.post(f"/v1/jobs/{job_id}/resume")
    assert resumed.status_code == 202, resumed.text
    assert resumed.json()["job_id"] == job_id
    assert resumed.json()["state"] == "succeeded"
    events = client.get(f"/v1/jobs/{job_id}/events").json()
    assert events[-1]["event"] == "job.completed"
    assert "reconciled" in events[-1]["data"]["diagnostic"]


def test_resume_starts_a_new_pull_when_the_model_is_still_missing(model_api) -> None:
    """Absent from the catalog means unknown, so a fresh pull continues it."""
    import asyncio

    client, transport, _settings = model_api
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {"models": []}
    job_id = _unknown_install(
        client,
        {
            "preview_id": "p1",
            "target_id": "ollama-local",
            "model_ref": "bge-m3:latest",
            "handle_id": "h1",
        },
    )
    resumed = client.post(f"/v1/jobs/{job_id}/resume")
    assert resumed.status_code == 202, resumed.text
    replacement = resumed.json()
    assert replacement["job_id"] != job_id
    assert replacement["state"] == "queued"
    old = client.get(f"/v1/jobs/{job_id}").json()
    assert old["state"] == "cancelled"
    payload = asyncio.run(
        client.app.state.container.jobs.payload(replacement["job_id"])
    )
    assert payload["resumed_from"] == job_id
    assert payload["handle_id"] != "h1"

    transport.stream_responses = {
        "http://127.0.0.1:11434/api/pull": [{"status": "success", "completed": 1}]
    }
    # The post-pull identity check re-reads the catalog, so the model must
    # appear there once the transfer is reported complete.
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A}]
    }
    from qa_service.worker import run_once

    assert asyncio.run(run_once(client.app.state.container)) == replacement["job_id"]
    assert client.get(f"/v1/jobs/{replacement['job_id']}").json()["state"] == "succeeded"


def test_resume_rejects_jobs_that_are_not_unresolved(model_api) -> None:
    client, _transport, _settings = model_api
    status = client.post("/v1/jobs/does-not-exist/resume")
    assert status.status_code == 404


def test_verification_failure_clears_stale_verified_roles(model_api) -> None:
    """A later failed verification must stop advertising the old role."""
    import asyncio

    client, transport, _settings = model_api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "bge-m3:latest", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    model_id = client.get("/v1/models").json()["items"][0]["model_id"]
    transport.post_responses = {
        "http://127.0.0.1:11434/api/embed": {"embeddings": [[1.0]]}
    }
    ok = client.post(
        f"/v1/models/{model_id}/verifications",
        json={"roles": ["embedder"]},
        headers={"Idempotency-Key": "verify-ok"},
    )
    assert ok.status_code == 202, ok.text
    assert client.get(f"/v1/models/{model_id}").json()["verified_roles"] == ["embedder"]

    # The runtime now fails the same role.
    transport.post_responses = {}

    class Failing:
        async def post_json(self, url, body):
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("embedding failed")

    container = client.app.state.container
    runtime = container.model_runtime
    runtime._runtime.swap_transport(Failing())
    runtime.swap_transport(Failing())
    failed = client.post(
        f"/v1/models/{model_id}/verifications",
        json={"roles": ["embedder"]},
        headers={"Idempotency-Key": "verify-failed"},
    )
    assert failed.status_code == 202, failed.text
    assert failed.json()["state"] == "failed"
    assert client.get(f"/v1/models/{model_id}").json()["verified_roles"] == []
    repository = container.model_repository
    assert asyncio.run(repository.models_with_verified_role("embedder")) == []


def test_retest_records_the_answer_and_rejects_a_stale_issue_revision(model_api) -> None:
    """A retest is a new answer attached to the issue, with issue-level CAS."""
    import json as _json

    client, transport, _settings = model_api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    kb = client.post("/v1/kbs", json={"name": "产品", "description": "安装"}).json()
    client.post(
        f"/v1/kbs/{kb['kb_id']}/documents",
        json={"kb_id": kb["kb_id"], "title": "安装", "text": "安装步骤：运行安装程序。"},
    )
    versions = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()
    client.post(
        f"/v1/versions/{versions[-1]['version_id']}/publish",
        json={"expected_active_version_id": versions[-1]["version_id"]},
    )
    chunk_id = client.post(
        "/v1/search", json={"question": "安装步骤", "top_k": 5}
    ).json()["hits"][0]["chunk_id"]
    profile = client.post(
        "/v1/inference-profiles",
        json={
            "roles": {
                role: {
                    "model_id": "ollama-local:qwen3:8b",
                    "exact_tag": "qwen3:8b",
                    "digest": _DIGEST_A,
                    "identity_status": "resolved",
                    "runtime_target_id": "ollama-local",
                }
                for role in ("generator", "support_checker", "token_counter")
            },
            "policy_default": "local_only",
        },
    ).json()
    sentence = _json.dumps({"text": "运行安装程序。", "citation_ids": [chunk_id]})
    transport.stream_responses = {
        "http://127.0.0.1:11434/api/generate": [{"response": sentence + "\n", "done": True}]
    }
    ask = client.post(
        "/v1/ask",
        json={
            "question": "安装步骤",
            "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
        },
        headers={"Idempotency-Key": "retest-seed"},
    )
    assert ask.status_code == 200, ask.text
    answer_id = ask.json()["answer"]["answer_id"]
    feedback = client.post(
        f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"}
    ).json()
    issue = client.get("/v1/issues").json()[0]
    assert issue["feedback_id"] == feedback["feedback_id"]

    stale = client.post(
        f"/v1/issues/{issue['issue_id']}/retest",
        json={"expected_issue_revision": 99},
        headers={"Idempotency-Key": "retest-stale"},
    )
    assert stale.status_code == 409, stale.text

    retested = client.post(
        f"/v1/issues/{issue['issue_id']}/retest",
        json={
            "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
            "expected_issue_revision": 0,
        },
    )
    assert retested.status_code == 202, retested.text
    retest_answer_id = retested.json()["answer"]["answer_id"]
    current = client.get(f"/v1/issues/{issue['issue_id']}").json()
    assert current["retest_answer_id"] == retest_answer_id
    assert current["retest_requested_at"]
    assert current["revision"] == 1
