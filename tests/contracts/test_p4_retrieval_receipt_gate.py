"""P4 Gate R4 amendment: server-computed retrieval receipts.

The receipt is *declarative evidence*: the DTO proves the claim is
self-consistent, never that the core actually ran that configuration. An
evaluator may only use it together with independently observable facts.
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from qa_contracts.answers import (
    Answer,
    RetrievalConfig,
    RetrievalReceipt,
    SearchResult,
)
from qa_contracts.selection import SelectionStatus


def _config(**changes: object) -> RetrievalConfig:
    values: dict[str, object] = {
        "keyword_profile": "zh-bm25-v1",
        "embedding_fingerprints": [],
        "rerank_enabled": False,
        "top_k": 10,
        "probe_budget": 20,
    }
    values.update(changes)
    return RetrievalConfig.model_validate(values)


def _receipt(mode: str, config: RetrievalConfig, **changes: object) -> RetrievalReceipt:
    values: dict[str, object] = {
        "receipt_id": "receipt_1",
        "effective_mode": mode,
        "config": config,
        "config_hash": config.fingerprint(),
    }
    values.update(changes)
    return RetrievalReceipt.model_validate(values)


def test_keyword_receipt_is_self_consistent_and_recomputable() -> None:
    config = _config()
    receipt = _receipt("keyword", config)
    assert receipt.config_hash == config.fingerprint()
    assert receipt.config_hash.startswith("sha256:")
    # Independent recomputation from a serialized copy must agree.
    dumped = json.loads(receipt.model_dump_json())
    recomputed = RetrievalConfig.model_validate(dumped["config"]).fingerprint()
    assert recomputed == receipt.config_hash


def test_config_hash_changes_with_top_k_and_rerank() -> None:
    base = _config().fingerprint()
    assert _config(top_k=11).fingerprint() != base
    with_rerank = _config(
        embedding_fingerprints=["fp"],
        rerank_enabled=True,
        rerank_model_digest="sha256:" + "a" * 64,
    )
    assert with_rerank.fingerprint() not in {base}


def test_tampered_or_foreign_hash_is_rejected() -> None:
    config = _config()
    with pytest.raises(ValidationError, match="does not match"):
        _receipt("keyword", config, config_hash="sha256:" + "0" * 64)
    with pytest.raises(ValidationError, match="does not match"):
        _receipt("keyword", config, config_hash="sha256:" + "a" * 64)


def test_mode_and_config_must_agree() -> None:
    with pytest.raises(ValidationError, match="cannot declare vectors"):
        _receipt("keyword", _config(embedding_fingerprints=["fp"]))
    with pytest.raises(ValidationError, match="require embedding fingerprints"):
        _receipt("fusion", _config())
    with pytest.raises(ValidationError, match="must declare reranking"):
        _receipt("fusion_rerank", _config(embedding_fingerprints=["fp"]))
    with pytest.raises(ValidationError, match="only fusion_rerank"):
        _receipt(
            "fusion",
            _config(
                embedding_fingerprints=["fp"],
                rerank_enabled=True,
                rerank_model_digest="sha256:" + "a" * 64,
            ),
        )
    with pytest.raises(ValidationError, match="requires its model digest"):
        _receipt(
            "fusion_rerank",
            _config(embedding_fingerprints=["fp"], rerank_enabled=True),
        )


def test_fingerprints_must_be_unique_and_are_order_insensitive() -> None:
    with pytest.raises(ValueError, match="unique"):
        _config(embedding_fingerprints=["a", "a"]).fingerprint()
    first = _config(embedding_fingerprints=["a", "b"]).fingerprint()
    second = _config(embedding_fingerprints=["b", "a"]).fingerprint()
    assert first == second


def test_hash_payload_carries_no_path_endpoint_or_credential() -> None:
    config = _config()
    dumped = json.loads(config.model_dump_json())
    assert set(dumped) == {
        "keyword_profile",
        "embedding_fingerprints",
        "rerank_enabled",
        "rerank_model_digest",
        "top_k",
        "probe_budget",
        "retrieval_fetch_k",
    }
    for forbidden in ("path", "endpoint", "url", "token", "credential"):
        assert not any(forbidden in key.lower() for key in dumped)


def test_old_payloads_without_receipt_still_load() -> None:
    target = {"kb_id": "kb", "version_id": "v1"}
    legacy = {
        "selection_result": {
            "status": "resolved",
            "mode": "explicit",
            "targets": [target],
        },
        "resolved_scope": {"scope_id": "s", "targets": [target]},
        "hits": [],
        "binding_id": "b1",
    }
    result = SearchResult.model_validate(legacy)
    assert result.retrieval_receipt is None
    assert result.selection_result.status is SelectionStatus.RESOLVED


def test_answer_can_carry_the_same_receipt_and_defaults_to_none() -> None:
    config = _config()
    receipt = _receipt("keyword", config)
    answer = Answer(
        answer_id="a1",
        session_id="s1",
        question="q",
        retrieval_receipt=receipt,
    )
    assert answer.retrieval_receipt == receipt
    assert Answer(answer_id="a2", session_id="s1", question="q").retrieval_receipt is None
    assert receipt.issued_at.tzinfo is not None


def test_receipts_are_per_request_not_shared() -> None:
    config = _config()
    first = _receipt("keyword", config, receipt_id="receipt_1")
    second = _receipt("keyword", config, receipt_id="receipt_2")
    assert first.receipt_id != second.receipt_id
    assert first.config_hash == second.config_hash


def test_openapi_exports_the_receipt_but_no_request_field() -> None:
    from pathlib import Path

    schema = json.loads(
        (Path(__file__).resolve().parents[2] / "docs" / "openapi.json").read_text(
            encoding="utf-8"
        )
    )
    components = schema["components"]["schemas"]
    assert "RetrievalReceipt" in components
    assert "RetrievalConfig" in components
    assert "retrieval_receipt" in components["SearchResult"]["properties"]
    # No request DTO may accept the receipt from a client.
    for name in ("SearchRequest", "AskRequest", "SubmitAnswer"):
        assert "retrieval_receipt" not in components[name].get("properties", {}), name
