"""Pure receipt construction: no server, provider or model calls."""

from __future__ import annotations

import hashlib
import json

from qa_contracts.answers import RetrievalConfig
from qa_service.receipts import build_receipt


def test_fetch_configuration_is_declared_without_changing_legacy_hashes() -> None:
    options = dict(keyword_profile="bm25", top_k=10, scope=None, binding=None)
    legacy = build_receipt(**options)
    expanded = build_receipt(**options, retrieval_fetch_k=30)
    assert legacy is not None and expanded is not None
    assert legacy.config.retrieval_fetch_k is None
    assert expanded.config.retrieval_fetch_k == 30
    assert expanded.config_hash != legacy.config_hash
    assert expanded.config_hash == expanded.config.fingerprint()
    legacy_payload = {
        "keyword_profile": "bm25", "embedding_fingerprints": [], "rerank_enabled": False,
        "rerank_model_digest": None, "top_k": 10, "probe_budget": 0,
    }
    expected = hashlib.sha256(json.dumps(
        legacy_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    assert legacy.config_hash == f"sha256:{expected}"
    assert RetrievalConfig.model_validate(legacy_payload).fingerprint() == legacy.config_hash
    again = build_receipt(**options, retrieval_fetch_k=30)
    assert again is not None and again.receipt_id != expanded.receipt_id
    assert again.config_hash == expanded.config_hash
