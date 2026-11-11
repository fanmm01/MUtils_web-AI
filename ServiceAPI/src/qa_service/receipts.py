"""Server-computed retrieval receipts (P4 R4).

The receipt records **what the server actually ran**: it is derived from the
selected scopes, the pinned binding and the assembled retriever, never from the
request body. It is declarative evidence — an evaluator must additionally check
the observable facts (scope vector refs, binding roles) before trusting it.

A client cannot influence it: request DTOs are separate models with
``extra="forbid"``, so a submitted ``retrieval_receipt`` field is a 422.
"""

from __future__ import annotations

import uuid

from qa_contracts.answers import (
    Answer,
    RetrievalConfig,
    RetrievalReceipt,
    SearchResult,
)
from qa_contracts.errors import ModelCapabilityMissing
from qa_contracts.models import InferenceBinding, ModelRole
from qa_contracts.selection import ResolvedScope

#: Mode reported when no vector index participates in the call.
KEYWORD = "keyword"
VECTOR = "vector"
FUSION = "fusion"
FUSION_RERANK = "fusion_rerank"


def _rerank_digest(binding: InferenceBinding | None) -> str | None:
    """The digest of the reranker the binding actually carries, if any."""
    if not isinstance(binding, InferenceBinding):
        return None
    for bound in binding.roles:
        if bound.role == ModelRole.RERANKER:
            return getattr(bound.identity, "digest", None)
    return None


def _embedding_fingerprints(scope: ResolvedScope | None) -> list[str]:
    """Fingerprints of the snapshots this call searched, when known.

    A keyword-only scope has no embedding fingerprint at all; inventing one from
    the version id would label the call ``vector`` and contradict what ran.
    """
    if scope is None:
        return []
    fingerprints = {
        str(getattr(target, "embedding_fingerprint", ""))
        for target in scope.targets
        if getattr(target, "embedding_fingerprint", None)
    }
    return sorted(fingerprints)


def _has_vector_scope(scope: ResolvedScope | None, scopes: list | None = None) -> bool:
    candidates = list(scopes or [])
    return bool(candidates) or bool(_embedding_fingerprints(scope))


def build_receipt(
    *,
    keyword_profile: str,
    top_k: int,
    probe_budget: int = 0,
    scope: ResolvedScope | None,
    binding: InferenceBinding | None,
    vector_scopes: list | None = None,
    retrieval_mode: str = "auto",
    retrieval_fetch_k: int | None = None,
) -> RetrievalReceipt | None:
    """Build the receipt for one search/answer call.

    ``vector_scopes`` are the concrete ``SearchScope`` objects the retriever
    used; their ``embedding_fingerprint`` values are the observable evidence
    that a vector arm actually ran. Keyword-only calls declare an empty list.

    ``retrieval_mode`` is the deployment's arm selection. ``auto`` infers the
    arm from what actually ran; an explicit arm is recorded as-is — and its
    consistency is enforced by the retrieval layer, which refuses an arm the
    snapshot cannot serve rather than degrading silently.
    """
    fingerprints = sorted(
        {
            str(getattr(item, "embedding_fingerprint", ""))
            for item in (vector_scopes or [])
            if getattr(item, "embedding_fingerprint", None) is not None
        }
    ) or _embedding_fingerprints(scope)
    rerank_digest = _rerank_digest(binding)
    rerank_enabled = rerank_digest is not None
    if retrieval_mode == "keyword":
        # A forced keyword arm searches only BM25, even over a vector snapshot.
        mode = KEYWORD
        fingerprints = []
        rerank_enabled = False
        rerank_digest = None
    elif retrieval_mode in {"vector", "fusion", "fusion_rerank"}:
        if not fingerprints:
            # The deployment forces a vector arm but no searched snapshot has a
            # vector index. Refuse with a mapped domain error: building the
            # receipt anyway would fail contract validation and surface as 500.
            raise ModelCapabilityMissing("embedder")
        mode = retrieval_mode
        rerank_enabled = retrieval_mode == FUSION_RERANK
        rerank_digest = rerank_digest if rerank_enabled else None
        if rerank_enabled and rerank_digest is None:
            raise ModelCapabilityMissing("reranker")
    elif not fingerprints:
        mode = KEYWORD
        rerank_enabled = False
        rerank_digest = None
    elif rerank_enabled:
        mode = FUSION_RERANK
    elif len(fingerprints) > 1:
        mode = FUSION
    else:
        mode = VECTOR
    config = RetrievalConfig(
        keyword_profile=keyword_profile,
        embedding_fingerprints=fingerprints,
        rerank_enabled=rerank_enabled,
        rerank_model_digest=rerank_digest,
        top_k=top_k,
        probe_budget=probe_budget,
        retrieval_fetch_k=retrieval_fetch_k,
    )
    return RetrievalReceipt(
        receipt_id=f"receipt_{uuid.uuid4().hex}",
        effective_mode=mode,
        config=config,
        config_hash=config.fingerprint(),
    )


def attach_to_search(result: SearchResult, receipt: RetrievalReceipt) -> SearchResult:
    return result.model_copy(update={"retrieval_receipt": receipt})


def attach_to_answer(answer: Answer, receipt: RetrievalReceipt) -> Answer:
    return answer.model_copy(update={"retrieval_receipt": receipt})


__all__ = [
    "FUSION",
    "FUSION_RERANK",
    "KEYWORD",
    "VECTOR",
    "attach_to_answer",
    "attach_to_search",
    "build_receipt",
]
