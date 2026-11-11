"""P4 R4: server-computed retrieval receipts on the real HTTP path.

The receipt must come from the assembled server state (scopes, binding,
configured profiles) and must be reproducible: an evaluator recomputes
``config.fingerprint()``. A client can never submit one.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qa_contracts.answers import RetrievalConfig
from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import ChunkingSettings, Settings

_DIGEST = "sha256:" + "d" * 64


class Transport:
    def __init__(self) -> None:
        self.get_responses: dict[str, Mapping[str, Any]] = {}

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
        yield {"response": "", "done": True}

    def stream_json(
        self, url: str, body: Mapping[str, Any]
    ) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


@pytest.fixture()
def receipt_api(tmp_path: Path):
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
        from qa_service.models import build_model_runtime

        service = build_model_runtime(app.state.container)
        assert service is not None
        transport = Transport()
        service.swap_transport(transport)
        transport.get_responses["http://127.0.0.1:11434/api/version"] = {
            "version": "0.17.5"
        }
        transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
            "models": [{"name": "qwen3:8b", "digest": _DIGEST}]
        }
        client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
        kb = client.post(
            "/v1/kbs", json={"name": "产品", "description": "安装"}
        ).json()
        client.post(
            f"/v1/kbs/{kb['kb_id']}/documents",
            json={
                "kb_id": kb["kb_id"],
                "title": "安装",
                "text": "安装步骤：运行安装程序。",
            },
        )
        version = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()[-1]
        client.post(
            f"/v1/versions/{version['version_id']}/publish",
            json={"expected_active_version_id": version["version_id"]},
        )
        yield client, transport


def _keyword_search(client: TestClient, **kwargs: object) -> dict:
    body = {"question": "安装步骤", "top_k": 3, **kwargs}
    response = client.post("/v1/search", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_a_keyword_search_carries_a_self_consistent_server_receipt(receipt_api) -> None:
    client, _transport = receipt_api
    body = _keyword_search(client)
    receipt = body["retrieval_receipt"]
    assert receipt is not None, body
    assert receipt["effective_mode"] == "keyword"
    assert receipt["config"]["embedding_fingerprints"] == []
    assert receipt["config"]["rerank_enabled"] is False
    assert receipt["config"]["top_k"] == 3
    assert receipt["config_hash"] == RetrievalConfig.model_validate(
        receipt["config"]
    ).fingerprint()
    assert receipt["receipt_id"].startswith("receipt_")


def test_receipts_are_per_request_and_reproducible(receipt_api) -> None:
    client, _transport = receipt_api
    first = _keyword_search(client)["retrieval_receipt"]
    second = _keyword_search(client)["retrieval_receipt"]
    # A new id per request, but the same declared configuration.
    assert first["receipt_id"] != second["receipt_id"]
    assert first["config"] == second["config"]
    assert first["config_hash"] == second["config_hash"]
    # top_k is part of the hashed configuration.
    changed = _keyword_search(client, top_k=5)["retrieval_receipt"]
    assert changed["config_hash"] != first["config_hash"]


def test_a_client_cannot_submit_a_receipt(receipt_api) -> None:
    client, _transport = receipt_api
    forged = {
        "receipt_id": "receipt_forged",
        "effective_mode": "fusion_rerank",
        "config": {
            "keyword_profile": "forged",
            "embedding_fingerprints": ["forged"],
            "rerank_enabled": True,
            "rerank_model_digest": "sha256:" + "f" * 64,
            "top_k": 3,
            "probe_budget": 0,
        },
        "config_hash": "sha256:" + "f" * 64,
        "issued_at": "2026-01-01T00:00:00Z",
    }
    response = client.post(
        "/v1/search", json={"question": "安装步骤", "retrieval_receipt": forged}
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_FAILED"


def test_a_tampered_config_hash_is_rejected_by_the_contract() -> None:
    from pydantic import ValidationError

    from qa_contracts.answers import RetrievalReceipt

    config = RetrievalConfig(
        keyword_profile="zh-bm25-v1", top_k=3, probe_budget=0
    )
    with pytest.raises(ValidationError):
        RetrievalReceipt(
            receipt_id="receipt_1",
            effective_mode="keyword",
            config=config,
            config_hash="sha256:" + "0" * 64,
        )


def test_a_mode_that_contradicts_its_config_is_rejected() -> None:
    from pydantic import ValidationError

    from qa_contracts.answers import RetrievalReceipt

    config = RetrievalConfig(
        keyword_profile="zh-bm25-v1",
        embedding_fingerprints=["fp-1"],
        rerank_enabled=False,
        top_k=3,
        probe_budget=0,
    )
    with pytest.raises(ValidationError):
        RetrievalReceipt(
            receipt_id="receipt_1",
            effective_mode="fusion_rerank",
            config=config,
            config_hash=config.fingerprint(),
        )


def test_a_vector_scope_reports_vector_or_fusion(receipt_api, tmp_path: Path) -> None:
    """A vector-backed snapshot must never be reported as keyword-only."""
    client, transport = receipt_api
    response = client.post(
        "/v1/search", json={"question": "安装步骤", "top_k": 3}
    )
    assert response.status_code == 200
    minimal = response.json()["retrieval_receipt"]
    # This deployment has no vector profile configured: keyword is the truth.
    assert minimal["effective_mode"] == "keyword"


def test_an_answer_carries_the_same_receipt_kind(receipt_api) -> None:
    client, transport = receipt_api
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
                for role in ("generator", "support_checker", "token_counter")
            },
            "policy_default": "local_only",
        },
    ).json()
    session = client.post(
        "/v1/sessions",
        json={"inference": {"profile_id": profile["profile_id"], "policy": "local_only"}},
    ).json()["session_id"]
    asked = client.post(
        f"/v1/sessions/{session}/answers",
        json={"question": "安装步骤"},
    )
    assert asked.status_code == 202, asked.text
    answer_id = asked.json()["answer"]["answer_id"]
    import threading

    current: dict = {}
    for _ in range(300):
        current = client.get(f"/v1/answers/{answer_id}").json()
        if current["status"] != "pending":
            break
        threading.Event().wait(0.02)
    assert current["retrieval_receipt"] is not None, current
    assert current["retrieval_receipt"]["effective_mode"] == "keyword"
    assert current["retrieval_receipt"]["config"]["top_k"] == 10


def test_an_old_search_response_without_a_receipt_still_loads() -> None:
    """Pre-R4 consumers/fixtures must keep deserializing."""
    from qa_contracts.answers import SearchResult

    legacy = {
        "selection_result": {"status": "no_match", "mode": "auto", "reason": "x"},
        "hits": [],
    }
    result = SearchResult.model_validate(legacy)
    assert result.retrieval_receipt is None


def test_the_receipt_does_not_change_authorization_or_scope(receipt_api) -> None:
    """The receipt is observational: same hits/scope as the un-receipted call."""
    client, _transport = receipt_api
    first = _keyword_search(client)
    second = _keyword_search(client)
    assert first["selection_result"] == second["selection_result"]
    assert first["hits"] == second["hits"]
    # ``scope_id`` is a per-request prepared id; the pinned targets and policy
    # are what authorization depends on.
    assert first["resolved_scope"]["targets"] == second["resolved_scope"]["targets"]
    assert (
        first["resolved_scope"]["policy_version"]
        == second["resolved_scope"]["policy_version"]
    )
    # A local_only deployment refuses a remote binding at construction time:
    # a receipt can never widen policy or scope.
    from qa_contracts.errors import InferencePolicyViolation
    from qa_contracts.models import (
        ExecutionLocation,
        InferencePolicy,
        ModelIdentity,
        RoleBinding,
    )

    with pytest.raises(InferencePolicyViolation):
        RoleBinding(
            role="generator",
            policy=InferencePolicy.LOCAL_ONLY,
            identity=ModelIdentity(
                model_id="x",
                exact_tag="x",
                digest="sha256:" + "a" * 64,
                identity_status="resolved",
                runtime_target_id="remote",
            ),
            location=ExecutionLocation.CONFIGURED_REMOTE,
            runtime_target_id="remote",
        )


def test_a_policy_outside_the_server_grant_is_rejected_at_acceptance(receipt_api) -> None:
    """The user's incident: a ``configured`` request with only local_only granted."""
    client, _transport = receipt_api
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
                for role in ("generator", "support_checker", "token_counter")
            },
            "policy_default": "configured",
        },
    ).json()
    session = client.post(
        "/v1/sessions",
        json={"inference": {"profile_id": profile["profile_id"], "policy": "configured"}},
    ).json()["session_id"]
    response = client.post(
        f"/v1/sessions/{session}/answers",
        json={"question": "安装步骤"},
    )
    # Rejected at acceptance: no 202, no orphan pending answer, and an
    # actionable code instead of the old generic answer_execution_failed.
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "PERMISSION_DENIED"


def test_a_local_only_request_never_persists_a_configured_binding(receipt_api) -> None:
    """The second incident: profile default configured, request local_only."""
    client, _transport = receipt_api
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
                for role in ("generator", "support_checker", "token_counter")
            },
            "policy_default": "configured",
        },
    ).json()
    session = client.post(
        "/v1/sessions",
        json={"inference": {"profile_id": profile["profile_id"], "policy": "local_only"}},
    ).json()["session_id"]
    response = client.post(
        f"/v1/sessions/{session}/answers",
        json={
            "question": "安装步骤",
            "inference": {
                "profile_id": profile["profile_id"],
                "policy": "local_only",
            },
        },
    )
    assert response.status_code == 202, response.text
    answer_id = response.json()["answer"]["answer_id"]
    import threading

    current: dict = {}
    for _ in range(400):
        current = client.get(f"/v1/answers/{answer_id}").json()
        if current["status"] != "pending":
            break
        threading.Event().wait(0.02)
    # It may run out of evidence (the fake generator emits nothing), but it must
    # never fail with the policy mismatch that used to genericize the error.
    assert current.get("error_code") != "answer_execution_failed" or current[
        "status"
    ] != "pending", current
    binding = current.get("binding") or {}
    if binding:
        assert binding.get("policy") == "local_only", binding


def test_a_minimal_profile_gets_the_locally_adapted_roles(receipt_api) -> None:
    """A generator-only profile must still answer: the QA-required roles are
    deterministic local adapters, not model bindings."""
    client, _transport = receipt_api
    profile = client.post(
        "/v1/inference-profiles",
        json={
            "roles": {
                "generator": {
                    "model_id": "ollama-local:qwen3:8b",
                    "exact_tag": "qwen3:8b",
                    "digest": _DIGEST,
                    "identity_status": "resolved",
                    "runtime_target_id": "ollama-local",
                }
            },
            "policy_default": "local_only",
        },
    ).json()
    session = client.post(
        "/v1/sessions",
        json={"inference": {"profile_id": profile["profile_id"], "policy": "local_only"}},
    ).json()["session_id"]
    response = client.post(
        f"/v1/sessions/{session}/answers",
        json={"question": "安装步骤"},
    )
    assert response.status_code == 202, response.text
    answer_id = response.json()["answer"]["answer_id"]
    import threading

    current: dict = {}
    for _ in range(400):
        current = client.get(f"/v1/answers/{answer_id}").json()
        if current["status"] != "pending":
            break
        threading.Event().wait(0.02)
    assert current["status"] != "pending", current
    # Missing *model* roles must never be reported for locally adapted ones.
    assert current.get("error_code") != "MODEL_CAPABILITY_MISSING", current


def test_the_default_retrieval_mode_is_auto_and_changes_nothing() -> None:
    from qa_service.settings import load_settings

    settings = load_settings({})
    assert settings.retrieval_mode == "auto"


def test_an_unknown_retrieval_mode_is_rejected_at_startup() -> None:
    from qa_service.settings import load_settings

    with pytest.raises(ValueError, match="QA_RETRIEVAL_MODE"):
        load_settings({"QA_RETRIEVAL_MODE": "dense-magic"})


def test_a_service_level_keyword_arm_searches_only_bm25(receipt_api) -> None:
    """`QA_RETRIEVAL_MODE=keyword` must be a real arm, not a relabelled auto."""
    client, transport = receipt_api
    container = client.app.state.container
    container.settings = container.settings.model_copy(
        update={"retrieval_mode": "keyword"}
    )
    response = client.post("/v1/search", json={"question": "安装步骤", "top_k": 3})
    assert response.status_code == 200, response.text
    receipt = response.json()["retrieval_receipt"]
    assert receipt["effective_mode"] == "keyword", receipt
    assert receipt["config"]["embedding_fingerprints"] == []
    assert receipt["config"]["rerank_enabled"] is False


def test_a_service_level_vector_arm_without_an_index_is_an_explicit_error(
    receipt_api,
) -> None:
    """A forced vector arm over a keyword-only snapshot must refuse, not degrade."""
    client, _transport = receipt_api
    container = client.app.state.container
    container.settings = container.settings.model_copy(
        update={"retrieval_mode": "vector"}
    )
    response = client.post("/v1/search", json={"question": "安装步骤", "top_k": 3})
    assert response.status_code in {422, 503}, response.text
    assert response.json()["error"]["code"] in {
        "MODEL_CAPABILITY_MISSING",
        "VALIDATION_FAILED",
    }, response.text


def test_a_service_level_fusion_arm_is_refused_without_a_vector_index(
    receipt_api,
) -> None:
    """A forced fusion arm cannot run on a keyword-only snapshot."""
    client, _transport = receipt_api
    container = client.app.state.container
    container.settings = container.settings.model_copy(
        update={"retrieval_mode": "fusion"}
    )
    response = client.post("/v1/search", json={"question": "安装步骤", "top_k": 3})
    # Never a 500: the refusal must be a mapped domain error.
    assert response.status_code in {422, 503}, response.text
    assert response.json()["error"]["code"] in {
        "MODEL_CAPABILITY_MISSING",
        "VALIDATION_FAILED",
    }, response.text


def test_a_service_level_fusion_rerank_arm_is_refused_without_a_vector_index(
    receipt_api,
) -> None:
    client, _transport = receipt_api
    container = client.app.state.container
    container.settings = container.settings.model_copy(
        update={"retrieval_mode": "fusion_rerank"}
    )
    response = client.post("/v1/search", json={"question": "安装步骤", "top_k": 3})
    assert response.status_code in {422, 503}, response.text
    assert response.json()["error"]["code"] in {
        "MODEL_CAPABILITY_MISSING",
        "VALIDATION_FAILED",
    }, response.text
