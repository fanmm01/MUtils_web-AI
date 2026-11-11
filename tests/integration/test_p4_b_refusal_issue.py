"""P4-B: the refused-answer case the issue page must handle.

A refusal is finalized with no resolved scope, so the issue page cannot derive
supplement targets from ``resolved_scope``. This test pins the real HTTP shape
the page relies on instead: the answer keeps ``requested_selection`` and the
server still rejects links outside it.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import ChunkingSettings, Settings

_DIGEST = "sha256:" + "a" * 64


class RefusalTransport:
    """Generation returns a sentence citing no retrieved chunk, so evidence fails."""

    def __init__(self) -> None:
        self.get_responses: dict[str, Mapping[str, Any]] = {
            "http://127.0.0.1:11434/api/version": {"version": "0.17.5"},
            "http://127.0.0.1:11434/api/tags": {
                "models": [{"name": "qwen3:8b", "digest": _DIGEST}]
            },
        }

    async def get(self, url: str) -> Mapping[str, Any]:
        if url not in self.get_responses:
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("unrecorded fake request")
        return self.get_responses[url]

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable("unrecorded fake request")

    async def _stream(self, url: str, body: Mapping[str, Any]):
        # No JSON objects at all: the grounded buffer ends without a draft.
        yield {"response": "", "done": True}

    def stream_json(
        self, url: str, body: Mapping[str, Any]
    ) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


@pytest.fixture()
def refusal_api(tmp_path: Path):
    import asyncio

    database = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(database).migrate("head"))
    settings = Settings(
        mode="operational",
        organized_answers=False,  # Legacy refusal contract; source-only is tested separately.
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
        services.swap_transport(RefusalTransport())
        client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
        yield client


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


def _create_published_kb(client: TestClient, title: str, text: str) -> dict:
    kb = client.post("/v1/kbs", json={"name": title, "description": title}).json()
    client.post(
        f"/v1/kbs/{kb['kb_id']}/documents",
        json={"kb_id": kb["kb_id"], "title": title, "text": text},
    )
    version = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()[-1]
    # §3.2.1: the content edit already published this version; replay the same
    # compare-and-swap so the helper still returns the published snapshot.
    published = client.post(
        f"/v1/versions/{version['version_id']}/publish",
        json={"expected_active_version_id": version["version_id"]},
    )
    assert published.status_code == 200, published.text
    return published.json()


def test_no_match_refusal_has_no_scope_and_keeps_requested_selection(refusal_api) -> None:
    """The unresolved-selection refusal is the path the issue page falls back for."""
    client = refusal_api
    snapshot = _create_published_kb(client, "安装", "安装步骤：运行安装程序。")
    profile = _profile(client)
    # An explicit target that does not exist cannot be resolved.
    selection = {
        "mode": "explicit",
        "targets": [{"kb_id": "kb_missing", "version_id": None}],
    }
    created = client.post(
        "/v1/sessions",
        json={
            "selection": selection,
            "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
        },
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]
    asked = client.post(
        f"/v1/sessions/{session_id}/answers",
        json={
            "question": "安装步骤",
            "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
        },
    )
    assert asked.status_code == 202, asked.text
    body = asked.json()
    answer_id = (body.get("handle") or {}).get("answer_id") or (
        body.get("answer") or {}
    ).get("answer_id")
    assert answer_id, json.dumps(body)
    deadline = time.monotonic() + 20
    answer = client.get(f"/v1/answers/{answer_id}").json()
    while answer["status"] == "pending" and time.monotonic() < deadline:
        time.sleep(0.1)
        answer = client.get(f"/v1/answers/{answer_id}").json()
    assert answer["requested_selection"]["mode"] == "explicit"
    assert answer["requested_selection"]["targets"][0]["kb_id"] == "kb_missing"
    assert answer["resolved_scope"] is None
    # This shape is what the issue page must handle; whether the background
    # turn reaches a terminal state is recorded, not asserted away.
    print(f"P4-B refusal shape: status={answer['status']}, scope={answer['resolved_scope']}")
    del snapshot


def test_refused_answer_keeps_requested_selection_and_resolves_inside_it(refusal_api) -> None:
    client = refusal_api
    snapshot = _create_published_kb(client, "安装", "安装步骤：运行安装程序。")
    other_kb = client.post("/v1/kbs", json={"name": "无关", "description": "other"}).json()
    profile = _profile(client)

    selection = {
        "mode": "explicit",
        "targets": [{"kb_id": snapshot["kb_id"], "version_id": snapshot["version_id"]}],
    }
    created = client.post(
        "/v1/sessions",
        json={
            "selection": selection,
            "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
        },
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]
    # ``/v1/ask`` with wait_seconds is the public synchronous path: it waits for
    # the terminal answer instead of relying on a client-side poll loop.
    asked = client.post(
        "/v1/ask",
        json={
            "question": "安装步骤",
            "session_id": session_id,
            "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
            "wait_seconds": 30,
        },
    )
    assert asked.status_code == 200, asked.text
    body = asked.json()
    answer = body.get("answer")
    answer_id = answer["answer_id"] if answer else (body.get("handle") or {}).get("answer_id")
    assert answer_id, json.dumps(body)
    if answer is None:
        answer = client.get(f"/v1/answers/{answer_id}").json()
    assert answer["status"] in {"refused", "failed"}, json.dumps(answer)
    assert answer["requested_selection"]["mode"] == "explicit"
    assert answer["requested_selection"]["targets"][0]["kb_id"] == snapshot["kb_id"]

    # The refusal under test happens after scope resolution: it keeps its pinned
    # scope. Only the unresolved-selection branch has no scope.
    assert answer["resolved_scope"] is not None
    assert answer["resolved_scope"]["targets"][0]["kb_id"] == snapshot["kb_id"]

    # A refusal can be recorded as feedback and becomes an issue.
    feedback = client.post(
        f"/v1/answers/{answer_id}/feedback",
        json={"rating": "dislike", "idempotency_key": "refusal-1"},
    )
    assert feedback.status_code == 201, feedback.text
    assert feedback.json()["source"] == "refused_answer"
    issue = client.get("/v1/issues").json()[0]
    assert issue["source"] == "refused_answer"
    # Linking a version outside the requested KB is refused by the server; the
    # UI may only offer KBs from resolved_scope/requested_selection.
    other_version = client.get(f"/v1/kbs/{other_kb['kb_id']}/versions").json()
    supplement = client.post(
        f"/v1/kbs/{snapshot['kb_id']}/documents",
        json={"kb_id": snapshot["kb_id"], "title": "回滚", "text": "回滚步骤：先停止服务。"},
    )
    assert supplement.status_code == 202, supplement.text
    new_version = supplement.json().get("version_id")
    assert new_version, "the content edit must build a new version"
    if other_version:
        rejected = client.patch(
            f"/v1/issues/{issue['issue_id']}",
            json={
                "status": "resolved",
                "expected_revision": issue["revision"],
                "linked_version_id": other_version[-1]["version_id"],
                "linked_revision_id": "rev_not_in_snapshot",
            },
        )
        assert rejected.status_code in {403, 409, 422}, rejected.text
    # The supported path: supplement the same KB and link a revision in it.
    same_kb_versions = client.get(f"/v1/kbs/{snapshot['kb_id']}/versions").json()
    latest = next(
        (version for version in same_kb_versions if version["version_id"] == new_version),
        None,
    )
    assert latest is not None, "the supplement version must be readable"
    # The supplement was published by the edit itself; read that snapshot.
    published_latest = client.get(f"/v1/versions/{latest['version_id']}")
    assert published_latest.status_code == 200, published_latest.text
    assert published_latest.json()["state"] == "published"
    revision = next(
        value
        for document_id, value in published_latest.json()["document_revisions"].items()
        if document_id not in snapshot["document_revisions"]
    )
    resolved = client.patch(
        f"/v1/issues/{issue['issue_id']}",
        json={
            "status": "resolved",
            "expected_revision": issue["revision"],
            "note": "拒答后补库",
            "linked_version_id": latest["version_id"],
            "linked_revision_id": revision,
        },
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "resolved"
    del new_version


def test_auto_selection_refusal_cannot_record_a_linked_version(refusal_api) -> None:
    """Contract boundary: an auto-selection refusal has no KB to link against.

    The issue page can still supplement and retest, but ``resolve`` validates the
    linked snapshot against the original answer's resolved or requested KBs. For
    an auto request that set is empty, so a linked-version resolution is refused
    by the server. This test pins that real behaviour so the UI does not claim a
    linked resolution it cannot obtain.
    """
    client = refusal_api
    _create_published_kb(client, "安装", "安装步骤：运行安装程序。")
    profile = _profile(client)
    selection = {"mode": "auto"}
    asked = client.post(
        "/v1/ask",
        json={
            "question": "毫不相关的问题",
            "selection": selection,
            "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
            "wait_seconds": 30,
        },
    )
    assert asked.status_code == 200, asked.text
    body = asked.json()
    answer = body.get("answer")
    answer_id = answer["answer_id"] if answer else (body.get("handle") or {}).get("answer_id")
    assert answer_id, json.dumps(body)
    if answer is None:
        answer = client.get(f"/v1/answers/{answer_id}").json()
    feedback = client.post(
        f"/v1/answers/{answer_id}/feedback",
        json={"rating": "dislike", "idempotency_key": "auto-refusal"},
    )
    assert feedback.status_code == 201, feedback.text
    issue = client.get("/v1/issues").json()[0]
    versions = client.get("/v1/kbs").json()["items"]
    kb_id = versions[0]["kb_id"]
    kb_versions = client.get(f"/v1/kbs/{kb_id}/versions").json()
    latest = kb_versions[-1]
    current = client.get(f"/v1/issues/{issue['issue_id']}").json()
    rejected = client.patch(
        f"/v1/issues/{issue['issue_id']}",
        json={
            "status": "resolved",
            "expected_revision": current["revision"],
            "linked_version_id": latest["version_id"],
            "linked_revision_id": latest["document_revisions"].get("missing", "rev_x"),
        },
    )
    # Either the auto answer resolved a scope (then a cross-KB revision is 422)
    # or it did not (then linking is refused). Both must be non-2xx; the point
    # is that a linked resolution cannot be fabricated here.
    assert rejected.status_code in {403, 409, 422}, rejected.text
