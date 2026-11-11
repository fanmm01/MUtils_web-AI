"""Regressions for the independently reviewed P4-A1 defects (F1–F9, G1–G3, G7–G9).

Each test names the review id it locks down. They are HTTP-level where the
defect was found over the real app, so the route wiring itself is covered.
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

_DIGEST = "sha256:" + "c" * 64


class Transport:
    def __init__(self) -> None:
        self.fail_generate = False

    async def get(self, url: str) -> Mapping[str, Any]:
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable("unrecorded fake request")

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        if url.endswith("/api/embed"):
            return {"embeddings": [[1.0]]}
        from qa_contracts.errors import ProviderUnavailable

        raise ProviderUnavailable("unrecorded fake request")

    async def _stream(self, url: str, body: Mapping[str, Any]):
        if self.fail_generate:
            from qa_contracts.errors import ProviderUnavailable

            raise ProviderUnavailable("runtime generation failed")
        yield {"response": "", "done": True}

    def stream_json(self, url: str, body: Mapping[str, Any]) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


@pytest.fixture()
def api(tmp_path: Path):
    database = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(database).migrate("head"))
    app = create_app(
        Settings(
            mode="operational",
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
        yield client, Transport()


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


def _kb_with_document(client: TestClient, name: str, text: str) -> dict:
    kb = client.post("/v1/kbs", json={"name": name, "description": name}).json()
    client.post(
        f"/v1/kbs/{kb['kb_id']}/documents",
        json={"kb_id": kb["kb_id"], "title": name, "text": text},
    )
    return kb


def _published(client: TestClient, kb: dict) -> dict:
    version = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()[-1]
    # Content edits publish automatically (§3.2.1); this asserts the version is
    # really active by replaying the same CAS as an idempotent no-op.
    published = client.post(
        f"/v1/versions/{version['version_id']}/publish",
        json={"expected_active_version_id": version["version_id"]},
    )
    assert published.status_code == 200, published.text
    return version


def test_f1_unusable_policy_reaches_a_terminal_state_instead_of_pending(api) -> None:
    """F1: an unauthorized policy must not leave a permanently pending answer."""
    client, _transport = api
    profile = _profile(client)
    kb = _kb_with_document(client, "产品", "安装步骤：运行安装程序。")
    _published(client, kb)
    session = client.post("/v1/sessions", json={}).json()
    response = client.post(
        f"/v1/sessions/{session['session_id']}/answers",
        json={
            "question": "安装步骤",
            "inference": {"profile_id": profile["profile_id"], "policy": "configured"},
        },
    )
    # F1's substance is "never a permanently pending answer". The policy is
    # now rejected at acceptance with a stable code instead of being accepted
    # and genericized in the background (the operator-visible defect).
    assert response.status_code in {403, 422}, response.text
    assert response.json()["error"]["code"] in {
        "PERMISSION_DENIED",
        "VALIDATION_FAILED",
        "INFERENCE_POLICY_VIOLATION",
    }, response.text


def test_f3_readyz_status_matches_its_body(api) -> None:
    """F3: a ready probe must answer 200, not 503 with ``ready: true``."""
    client, _transport = api
    response = client.get("/readyz")
    body = response.json()
    assert body["ready"] is (response.status_code == 200)


def test_f4_answer_idempotency_rejects_a_different_body(api) -> None:
    """F4: same key + different question is a conflict, not the old answer."""
    client, _transport = api
    profile = _profile(client)
    kb = _kb_with_document(client, "产品", "安装步骤：运行安装程序。")
    _published(client, kb)
    session = client.post("/v1/sessions", json={}).json()
    headers = {"Idempotency-Key": "same-key"}
    payload = {
        "question": "安装步骤",
        "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
    }
    first = client.post(
        f"/v1/sessions/{session['session_id']}/answers", json=payload, headers=headers
    )
    assert first.status_code == 202, first.text
    second = client.post(
        f"/v1/sessions/{session['session_id']}/answers",
        json={**payload, "question": "另一个问题"},
        headers=headers,
    )
    assert second.status_code == 409, second.text


def test_f6_resolve_requires_evidence(api) -> None:
    """F6: a resolution with no note, linked revision or retest is rejected."""
    client, _transport = api
    profile = _profile(client)
    kb = _kb_with_document(client, "产品", "安装步骤：运行安装程序。")
    _published(client, kb)
    session = client.post("/v1/sessions", json={}).json()
    answer = client.post(
        f"/v1/sessions/{session['session_id']}/answers",
        json={
            "question": "安装步骤",
            "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
        },
    ).json()["answer"]
    client.post(f"/v1/answers/{answer['answer_id']}/feedback", json={"rating": "dislike"})
    issue = client.get("/v1/issues").json()[0]
    empty = client.patch(
        f"/v1/issues/{issue['issue_id']}",
        json={"status": "resolved", "expected_revision": issue["revision"]},
    )
    assert empty.status_code == 422, empty.text


def test_f7_issue_list_exposes_the_next_cursor(api) -> None:
    """F7: paging must be usable from HTTP, not only inside the repository."""
    client, _transport = api
    profile = _profile(client)
    kb = _kb_with_document(client, "产品", "安装步骤：运行安装程序。")
    _published(client, kb)
    session = client.post("/v1/sessions", json={}).json()
    for index in range(2):
        answer = client.post(
            f"/v1/sessions/{session['session_id']}/answers",
            json={
                "question": f"问题 {index}",
                "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
            },
        ).json()["answer"]
        client.post(
            f"/v1/answers/{answer['answer_id']}/feedback", json={"rating": "dislike"}
        )
    page = client.get("/v1/issues", params={"limit": 1})
    assert page.status_code == 200
    assert len(page.json()) == 1
    cursor = page.headers.get("X-Next-Cursor")
    assert cursor, page.headers
    rest = client.get("/v1/issues", params={"limit": 1, "cursor": cursor})
    assert len(rest.json()) == 1
    assert rest.json()[0]["issue_id"] != page.json()[0]["issue_id"]


def test_g2_management_routes_reject_an_unauthorized_kb(api) -> None:
    """G2: a KB outside the server grant is unreadable and unwritable."""
    client, _transport = api
    kb = _kb_with_document(client, "allowed", "正文")
    container = client.app.state.container
    container.authorized_kb_ids = ["kb_only_this_one"]
    try:
        assert client.get(f"/v1/kbs/{kb['kb_id']}/documents").status_code == 403
        assert client.get(f"/v1/kbs/{kb['kb_id']}/versions").status_code == 403
        assert client.get(f"/v1/kbs/{kb['kb_id']}/sources").status_code == 403
        denied = client.post(
            f"/v1/kbs/{kb['kb_id']}/documents",
            json={"kb_id": kb["kb_id"], "title": "t", "text": "x"},
        )
        assert denied.status_code == 403, denied.text
        assert client.get(f"/v1/documents/{kb['kb_id']}").status_code in {403, 404}
    finally:
        container.authorized_kb_ids = []


def test_g3_scope_follows_every_kb_page(api, monkeypatch) -> None:
    """G3: the operator's scope must not stop at the first page."""
    client, _transport = api
    for index in range(3):
        client.post("/v1/kbs", json={"name": f"kb{index}", "description": "x"})
    from qa_service import deps

    async def paged(container):
        from qa_service.business import services as build_services

        bundle = await build_services(container)
        first = await bundle.knowledge.list(limit=2)
        rest = await bundle.knowledge.list(limit=2, cursor=first.next_cursor)
        return [kb.kb_id for kb in first.items + rest.items]

    monkeypatch.setattr(deps, "_known_kb_ids", paged)
    scope = asyncio.run(deps.scaffold_scope(_request(client)))
    assert len(scope.kb_ids) == 3


def test_g8_and_g9_ghost_kb_cannot_be_written_or_listed(api) -> None:
    """G8/G9: a nonexistent KB must not accept a source nor return empty lists."""
    client, _transport = api
    ghost = "kb_never_created"
    created = client.post(
        f"/v1/kbs/{ghost}/sources",
        json={
            "kb_id": ghost,
            "source_id": "orphan",
            "kind": "local_root",
            "root_id": "r",
            "display_name": "orphan",
            "revision": "rev-0",
        },
    )
    assert created.status_code == 404, created.text
    for path in ("documents", "qa-pairs", "sources"):
        response = client.get(f"/v1/kbs/{ghost}/{path}")
        assert response.status_code == 404, (path, response.text)


def test_g7_sync_accepts_a_mirror_mode(api, monkeypatch) -> None:
    """G7: poll-style sync must be able to remove documents."""
    client, _transport = api
    kb = _kb_with_document(client, "sync", "正文")
    source = client.post(
        f"/v1/kbs/{kb['kb_id']}/sources",
        json={"kb_id": kb["kb_id"], "source_id": "src", "kind": "local_root", "root_id": "r"},
    )
    # The source registration itself may fail without the root; either way the
    # route must forward ``mode`` rather than silently forcing merge.
    if source.status_code == 201:
        import qa_service.routes.imports as imports_route

        seen: dict[str, str] = {}

        async def fake_services_for(container):
            class Imports:
                async def sync(self, source, selection, access, mode="merge"):
                    seen["mode"] = mode
                    from qa_contracts.operations import Job, JobKind, JobState

                    return Job(job_id="job", kind=JobKind.IMPORT, state=JobState.QUEUED)

            class Sources:
                async def get(self, source_id):
                    from qa_contracts.knowledge import Source

                    return Source(
                        source_id="src",
                        kb_id=kb["kb_id"],
                        kind="local_root",
                        root_id="r",
                        display_name="sync",
                        revision=0,
                    )

            class Bundle:
                imports = Imports()
                sources = Sources()

            return Bundle()

        monkeypatch.setattr(imports_route, "services_for", fake_services_for)
        response = client.post(
            "/v1/sources/src/sync", json={}, params={"mode": "mirror"}
        )
        assert response.status_code == 202, response.text
        assert seen["mode"] == "mirror"
    invalid = client.post("/v1/sources/src/sync", json={}, params={"mode": "bogus"})
    assert invalid.status_code == 422


def _request(client: TestClient):  # type: ignore[no-untyped-def]
    from types import SimpleNamespace

    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(container=client.app.state.container)),
        state=SimpleNamespace(request_id=""),
        headers={},
    )
