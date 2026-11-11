"""Receipt-specific negative cases closing the R4 coverage gaps."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from Evaluation.dataset import Case, Qrel
from Evaluation.provenance import build_provenance
from Evaluation.report import (
    Observation,
    _report_digest,
    build_report,
    compare_ablations,
    load_support_review,
    write_report,
)

from qa_contracts.answers import RetrievalConfig, RetrievalReceipt
from qa_contracts.evaluation import (
    EvaluationDataset,
    EvaluationEnvironment,
    EvaluationScope,
    RetrievedEvidence,
)

MANIFEST = "sha256:" + "a" * 64
CASES = "sha256:" + "b" * 64
QRELS = "sha256:" + "c" * 64
FP = "fp-vector-arm"


def _case() -> Case:
    return Case.model_validate(
        {
            "case_id": "c1",
            "question": "q",
            "answerable": True,
            "required_kbs": ["kb1"],
            "candidate_kbs": ["kb1"],
            "conversation_group": "s1",
            "source_documents": ["doc1"],
            "split": "smoke",
            "language": "zh",
            "difficulty": "normal",
            "expected_selection": "resolved",
        }
    )


def _qrel() -> Qrel:
    return Qrel(
        case_id="c1",
        kb_id="kb1",
        version_id="v1",
        revision_id="r1",
        chunk_id="chunk1",
        locator={"kind": "markdown_lines", "start_line": 1, "end_line": 2},
        document_key="doc1",
    )


def _receipt(
    mode: str,
    *,
    receipt_id: str = "receipt_1",
    fingerprints: list[str] | None = None,
    rerank: str | None = None,
) -> RetrievalReceipt:
    config = RetrievalConfig(
        keyword_profile="zh-bm25-v1",
        embedding_fingerprints=fingerprints or [],
        rerank_enabled=rerank is not None,
        rerank_model_digest=rerank,
        top_k=10,
        probe_budget=0,
    )
    return RetrievalReceipt(
        receipt_id=receipt_id,
        effective_mode=mode,
        config=config,
        config_hash=config.fingerprint(),
    )


def _report(
    mode: str,
    *,
    chunk: str = "chunk1",
    fingerprints: list[str] | None = None,
    model_digests: list[str] | None = None,
):
    observation = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[
            RetrievedEvidence(kb_id="kb1", version_id="v1", revision_id="r1", chunk_id=chunk)
        ],
    )
    return build_report(
        f"rep-{mode}",
        EvaluationDataset(
            manifest_hash=MANIFEST,
            cases_hash=CASES,
            qrels_hash=QRELS,
            split="smoke",
            licensed=True,
            case_count=1,
        ),
        EvaluationScope(
            published_versions={"kb1": "v1"},
            mode=mode,
            embedding_fingerprints=fingerprints or [],
            model_digests=model_digests or [],
        ),
        EvaluationEnvironment(os="test", python="3.12"),
        [observation],
        [],
        [_qrel().model_copy(update={"chunk_id": chunk})],
    )[0]


def _prov(report, run_id: str, receipt=None):
    return build_provenance(
        run_id=run_id,
        source="recorded_fixture",
        service_build={},
        retrieval_config=None,
        pinned_versions=dict(report.scope.published_versions),
        manifest_hash=report.dataset.manifest_hash,
        cases_hash=report.dataset.cases_hash,
        qrels_hash=report.dataset.qrels_hash,
        started_at="2026-11-09T00:00:00Z",
        receipts=[receipt] if receipt is not None else None,
    ).model_copy(update={"report_digest": _report_digest(report)})


def test_provenance_accepts_a_receipt_dict_and_rejects_foreign_values() -> None:
    receipt = _receipt("fusion", fingerprints=[FP])
    report = _report("fusion", fingerprints=[FP])
    kwargs = dict(
        run_id="run_a",
        source="recorded_fixture",
        service_build={},
        retrieval_config=None,
        pinned_versions={"kb1": "v1"},
        manifest_hash=MANIFEST,
        cases_hash=CASES,
        qrels_hash=QRELS,
        started_at="2026-11-09T00:00:00Z",
    )
    from_dict = build_provenance(**kwargs, receipts=[receipt.model_dump(mode="json")])
    assert from_dict.retrieval_receipt_id == "receipt_1"
    with pytest.raises(ValueError, match="contract model or its JSON"):
        build_provenance(**kwargs, receipts=[object()])
    assert report.scope.mode == "fusion"


@pytest.mark.parametrize(
    ("declared", "observed", "message"),
    [
        ({"rerank": None}, [], "requires a reranker model digest"),
        ({"rerank": "sha256:" + "d" * 64}, [], "requires observed model digests"),
    ],
)
def test_rerank_receipt_needs_a_digest_and_observed_models(
    declared: dict[str, object], observed: list[str], message: str
) -> None:
    report = _report("fusion_rerank", fingerprints=[FP], model_digests=observed)
    receipt = _receipt("fusion_rerank", fingerprints=[FP], rerank="sha256:" + "d" * 64)
    if declared["rerank"] is None:
        config = RetrievalConfig(
            keyword_profile="zh-bm25-v1",
            embedding_fingerprints=[FP],
            rerank_enabled=True,
            rerank_model_digest="sha256:" + "d" * 64,
            top_k=10,
            probe_budget=0,
        )
        receipt = receipt.model_copy(update={"config": config, "config_hash": config.fingerprint()})
        # A receipt that declares reranking but names no digest cannot exist via
        # the validator, so the guard is exercised through the provenance config.
        tampered_config = config.model_dump(mode="json")
        tampered_config["rerank_model_digest"] = None
        provenance = _prov(report, "run_a").model_copy(
            update={
                "retrieval_mode": "fusion_rerank",
                "retrieval_receipt_id": "receipt_1",
                "retrieval_config": tampered_config,
                "mode_verification": "server_reported",
            }
        )
    else:
        provenance = _prov(report, "run_a", receipt)
    keyword = _report("keyword", chunk="chunk_b")
    with pytest.raises(ValueError, match=message):
        compare_ablations(
            [report, keyword],
            provenances=[provenance, _prov(keyword, "run_b")],
        )


def test_receipt_naming_a_reranker_while_disabled_is_rejected() -> None:
    report = _report("fusion", fingerprints=[FP])
    provenance = _prov(report, "run_a", _receipt("fusion", fingerprints=[FP]))
    tampered = provenance.model_copy(
        update={
            "retrieval_config": {
                **provenance.retrieval_config,
                "rerank_enabled": False,
                "rerank_model_digest": "sha256:" + "e" * 64,
            }
        }
    )
    keyword = _report("keyword", chunk="chunk_b")
    with pytest.raises(ValueError, match="names a reranker while reranking is disabled"):
        compare_ablations([report, keyword], provenances=[tampered, _prov(keyword, "run_b")])


def test_two_arms_may_not_reuse_one_receipt() -> None:
    fusion = _report("fusion", fingerprints=[FP])
    keyword = _report("keyword", chunk="chunk_b")
    shared = _receipt("fusion", receipt_id="receipt_same", fingerprints=[FP])
    keyword_copy = shared.model_copy(
        update={
            "effective_mode": "keyword",
            "config": RetrievalConfig(keyword_profile="zh-bm25-v1", top_k=10, probe_budget=0),
        }
    )
    keyword_copy = keyword_copy.model_copy(
        update={"config_hash": keyword_copy.config.fingerprint()}
    )
    with pytest.raises(ValueError, match="must not reuse one server receipt"):
        compare_ablations(
            [fusion, keyword],
            provenances=[
                _prov(fusion, "run_a", shared),
                _prov(keyword, "run_b", keyword_copy),
            ],
        )


def test_multiple_request_receipts_are_compared_and_any_cross_run_reuse_is_rejected(
    tmp_path: Path,
) -> None:
    fusion = _report("fusion", fingerprints=[FP])
    keyword = _report("keyword", chunk="chunk_b")
    first = _receipt("fusion", receipt_id="receipt_f1", fingerprints=[FP])
    second = _receipt("fusion", receipt_id="receipt_shared", fingerprints=[FP])
    keyword_receipt = _receipt("keyword", receipt_id="receipt_k1")
    fusion_provenance = build_provenance(
        run_id="run_fusion", source="recorded_fixture", service_build={}, retrieval_config=None,
        pinned_versions={"kb1": "v1"}, manifest_hash=MANIFEST, cases_hash=CASES,
        qrels_hash=QRELS, started_at="2026-11-09T00:00:00Z", receipts=[first, second],
    ).model_copy(update={"report_digest": _report_digest(fusion)})
    keyword_provenance = _prov(keyword, "run_keyword", keyword_receipt)
    result = compare_ablations(
        [fusion, keyword], provenances=[fusion_provenance, keyword_provenance],
    )
    assert result["provenance_verified"] is True
    assert result["receipt_ids"]["fusion"] == ["receipt_f1", "receipt_shared"]
    assert result["receipt_ids"]["keyword"] == ["receipt_k1"]
    assert result["retrieval_receipts"]["fusion"] is None
    write_report(
        fusion, {"run_provenance": fusion_provenance.model_dump(mode="json")}, tmp_path,
    )
    saved = json.loads((tmp_path / "provenance.json").read_text(encoding="utf-8"))
    assert saved["receipt_ids"] == ["receipt_f1", "receipt_shared"]

    # An id hidden beyond a run's first receipt must still prevent reuse.
    reused = keyword_provenance.model_copy(update={"receipt_ids": ["receipt_k1", "receipt_shared"]})
    with pytest.raises(ValueError, match="must not reuse one server receipt"):
        compare_ablations([fusion, keyword], provenances=[fusion_provenance, reused])

    mismatched = fusion_provenance.model_copy(update={"retrieval_mode": "vector"})
    with pytest.raises(ValueError, match="mode disagrees"):
        compare_ablations([fusion, keyword], provenances=[mismatched, keyword_provenance])


def test_receipt_mode_must_match_the_report_label() -> None:
    fusion = _report("fusion", fingerprints=[FP])
    keyword = _report("keyword", chunk="chunk_b")
    mismatched = _prov(fusion, "run_a", _receipt("keyword"))
    with pytest.raises(ValueError, match="mode disagrees"):
        compare_ablations([fusion, keyword], provenances=[mismatched, _prov(keyword, "run_b")])


def test_support_review_rejects_a_non_mapping_cases_field(tmp_path: Path) -> None:
    path = tmp_path / "review.json"
    path.write_text(
        json.dumps(
            {
                "reviewed_by": "r",
                "review_type": "owner_self_check",
                "dataset": {"manifest_hash": MANIFEST, "cases_hash": CASES, "qrels_hash": QRELS},
                "cases": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cases mapping"):
        load_support_review(path)


def test_support_review_leaves_unlisted_cases_untouched() -> None:
    from Evaluation.report import apply_support_review

    observation = Observation(
        case=_case(), predicted_kbs=["kb1"], selection_status="resolved", retrieved=[]
    )
    reviewed = apply_support_review(
        [observation],
        {
            "reviewed_by": "r",
            "review_type": "owner_self_check",
            "dataset": {"manifest_hash": MANIFEST, "cases_hash": CASES, "qrels_hash": QRELS},
            "cases": {},
        },
        dataset_manifest_hash=MANIFEST,
        dataset_cases_hash=CASES,
        dataset_qrels_hash=QRELS,
    )
    assert reviewed[0].human_reviewed_citations == 0
