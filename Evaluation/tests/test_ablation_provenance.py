"""Ablation comparison: relabelled-copy rejection, positive arms, zero gain.

Provenance is caller-supplied, so it is never a trusted root (review 01/86/16).
The trustworthy signal is the per-case observation signature; provenance only
documents which run produced it and whether a server vouched for the mode.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from Evaluation.dataset import Case, Qrel
from Evaluation.provenance import RunProvenance
from Evaluation.report import (
    Observation,
    _answer_digest,
    _report_digest,
    build_report,
    compare_ablations,
    write_report,
)

from qa_contracts.evaluation import (
    EvaluationDataset,
    EvaluationEnvironment,
    EvaluationScope,
    RetrievedEvidence,
)

MANIFEST = "sha256:" + "a" * 64
CASES = "sha256:" + "b" * 64
QRELS = "sha256:" + "c" * 64


def _case() -> Case:
    return Case.model_validate(
        {
            "case_id": "c1",
            "question": "如何安装？",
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


def _evidence(chunk: str = "chunk1") -> RetrievedEvidence:
    return RetrievedEvidence(kb_id="kb1", version_id="v1", revision_id="r1", chunk_id=chunk)


VECTOR_FP = "fp-vector-arm"


def _report(
    mode: str,
    *,
    chunk: str = "chunk1",
    answer: str = "答案",
    fingerprints: list[str] | None = None,
):
    observation = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence(chunk)],
        cited_evidence=(_evidence(chunk),),
        answer_digest=_answer_digest(answer),
        citation_valid=(True,),
    )
    report, _ = build_report(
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
        ),
        EvaluationEnvironment(os="test", python="3.12", live=False),
        [observation],
        [],
        [_qrel()],
    )
    return report


def _receipt(
    mode: str,
    *,
    receipt_id: str,
    fingerprints: list[str] | None = None,
    rerank: str | None = None,
    top_k: int = 10,
):
    """A server-issued receipt as the frozen contract models it."""
    from qa_contracts.answers import RetrievalConfig, RetrievalReceipt

    config = RetrievalConfig(
        keyword_profile="zh-bm25-v1",
        embedding_fingerprints=fingerprints or [],
        rerank_enabled=rerank is not None,
        rerank_model_digest=rerank,
        top_k=top_k,
        probe_budget=0,
    )
    return RetrievalReceipt(
        receipt_id=receipt_id,
        effective_mode=mode,
        config=config,
        config_hash=config.fingerprint(),
    )


def _prov(
    report,
    *,
    run_id: str,
    verified: bool,
    receipt=None,
    fingerprints: list[str] | None = None,
) -> RunProvenance:
    return RunProvenance(
        run_id=run_id,
        source="recorded_fixture",
        service_build={"health": {"status": "ok"}},
        retrieval_config_hash=(receipt.config_hash if receipt is not None else None),
        retrieval_mode=report.scope.mode if verified else None,
        retrieval_receipt_id=receipt.receipt_id if receipt is not None else None,
        retrieval_config=(receipt.config.model_dump(mode="json") if receipt is not None else {}),
        mode_verification="server_reported" if verified else "unverified",
        pinned_versions=dict(report.scope.published_versions),
        dataset_manifest_hash=report.dataset.manifest_hash,
        dataset_cases_hash=report.dataset.cases_hash,
        dataset_qrels_hash=report.dataset.qrels_hash,
        started_at="2026-11-09T00:00:00Z",
        report_digest=_report_digest(report),
    )


def test_relabelled_copy_with_forged_provenance_is_rejected() -> None:
    """The reviewer's attack: same observations, new label, self-made receipt."""
    fusion = _report("fusion", fingerprints=[VECTOR_FP])
    relabelled = fusion.model_copy(
        update={"scope": fusion.scope.model_copy(update={"mode": "keyword"})}
    )
    # The attacker also fabricates a second receipt so the modes never disagree.
    provenances = [
        _prov(
            fusion,
            run_id="run_a",
            verified=True,
            receipt=_receipt("fusion", receipt_id="receipt_a", fingerprints=[VECTOR_FP]),
        ),
        _prov(
            relabelled,
            run_id="run_b",
            verified=True,
            receipt=_receipt("keyword", receipt_id="receipt_b"),
        ),
    ]
    # The relabelled arm's own receipt says "keyword", but its observations
    # carry a vector fingerprint: the observable facts contradict the claim.
    with pytest.raises(ValueError, match="receipt declares none|mode disagrees"):
        compare_ablations([fusion, relabelled], provenances=provenances)


def test_identical_arms_are_rejected_when_either_arm_self_declares() -> None:
    fusion = _report("fusion", chunk="chunk_same")
    keyword = _report("keyword", chunk="chunk_same")
    mix = [
        _prov(
            fusion,
            run_id="run_a",
            verified=True,
            receipt=_receipt("fusion", receipt_id="receipt_a", fingerprints=[VECTOR_FP]),
        ),
        _prov(keyword, run_id="run_b", verified=False),
    ]
    # One arm carries a server receipt, the other does not: that is not an
    # ablation, and the fusion receipt also contradicts the keyword arm's
    # vector-free observations only if it reached that arm.
    with pytest.raises(ValueError):
        compare_ablations([fusion, keyword], provenances=mix)


def test_equal_observations_without_provenance_are_rejected() -> None:
    fusion = _report("fusion")
    keyword = _report("keyword")
    with pytest.raises(ValueError, match="provenance sidecar"):
        compare_ablations([fusion, keyword])


def test_distinct_observations_compare_but_stay_unverified() -> None:
    """Layer 1: different evidence is a real observation, not a verified ablation."""
    fusion = _report("fusion", chunk="chunk_fusion", fingerprints=[VECTOR_FP])
    keyword = _report("keyword", chunk="chunk_diff", answer="不同答案")
    provenances = [
        _prov(fusion, run_id="run_a", verified=False),
        _prov(keyword, run_id="run_b", verified=False),
    ]
    result = compare_ablations([fusion, keyword], provenances=provenances)
    assert result["provenance_verified"] is False
    assert result["not_a_verified_ablation"] is True
    assert result["deltas_vs"] == "fusion"
    assert "keyword" in result["runs"]


def test_server_reported_arms_still_record_their_deltas() -> None:
    fusion = _report("fusion", chunk="chunk_fusion", fingerprints=[VECTOR_FP])
    keyword = _report("keyword", chunk="chunk_diff", answer="不同答案")
    provenances = [
        _prov(
            fusion,
            run_id="run_a",
            verified=True,
            receipt=_receipt("fusion", receipt_id="receipt_a", fingerprints=[VECTOR_FP]),
        ),
        _prov(
            keyword,
            run_id="run_b",
            verified=True,
            receipt=_receipt("keyword", receipt_id="receipt_b"),
        ),
    ]
    result = compare_ablations([fusion, keyword], provenances=provenances)
    # Both arms carry self-consistent receipts and agree with their observations.
    assert result["provenance_verified"] is True
    assert result["not_a_verified_ablation"] is False
    assert result["retrieval_receipts"]["fusion"] == "receipt_a"
    assert result["run_fingerprints"]["fusion"] != result["run_fingerprints"]["keyword"]


def test_zero_gain_requires_distinct_observations_but_equal_metrics() -> None:
    """(c) legit zero gain: the arms observed different evidence yet scored alike."""
    fusion = _report("fusion", chunk="chunk_a", fingerprints=[VECTOR_FP])
    keyword = _report("keyword", chunk="chunk_b")
    provenances = [
        _prov(fusion, run_id="run_a", verified=False),
        _prov(keyword, run_id="run_b", verified=False),
    ]
    result = compare_ablations([fusion, keyword], provenances=provenances)
    assert result["provenance_verified"] is False
    assert result["not_a_verified_ablation"] is True
    zero_gain = result["zero_gain_observation"]
    assert zero_gain["status"] == "zero_gain_observation"
    assert zero_gain["counts_toward_ablation"] is False
    assert set(zero_gain["arms"]) == {"fusion", "keyword"}


def test_identical_observations_are_rejected_without_any_receipt() -> None:
    """Even a bare unverified pair must be refused: it is a relabelled copy."""
    fusion = _report("fusion", chunk="chunk_same", fingerprints=[VECTOR_FP])
    keyword = _report("keyword", chunk="chunk_same")
    provenances = [
        _prov(fusion, run_id="run_a", verified=False),
        _prov(keyword, run_id="run_b", verified=False),
    ]
    with pytest.raises(ValueError, match="relabelled duplicate"):
        compare_ablations([fusion, keyword], provenances=provenances)


def test_duplicate_run_identity_or_report_mismatch_is_rejected() -> None:
    fusion = _report("fusion", chunk="chunk_fusion", fingerprints=[VECTOR_FP])
    keyword = _report("keyword", chunk="chunk_keyword")
    same_run = [
        _prov(
            fusion,
            run_id="run_a",
            verified=True,
            receipt=_receipt("fusion", receipt_id="receipt_a", fingerprints=[VECTOR_FP]),
        ),
        _prov(
            keyword,
            run_id="run_a",
            verified=True,
            receipt=_receipt("keyword", receipt_id="receipt_b"),
        ),
    ]
    with pytest.raises(ValueError, match="distinct run identities"):
        compare_ablations([fusion, keyword], provenances=same_run)

    tampered = _prov(
        keyword,
        run_id="run_b",
        verified=True,
        receipt=_receipt("keyword", receipt_id="receipt_b"),
    ).model_copy(update={"report_digest": "sha256:" + "f" * 64})
    with pytest.raises(ValueError, match="does not match report contents"):
        compare_ablations(
            [fusion, keyword],
            provenances=[
                _prov(
                    fusion,
                    run_id="run_a",
                    verified=True,
                    receipt=_receipt("fusion", receipt_id="receipt_a", fingerprints=[VECTOR_FP]),
                ),
                tampered,
            ],
        )


def test_written_report_emits_a_provenance_sidecar(tmp_path: Path) -> None:
    fusion = _report("fusion", chunk="chunk_fusion")
    provenance = _prov(fusion, run_id="run_a", verified=False)
    json_path, md_path = write_report(
        fusion, {"run_provenance": provenance.model_dump(mode="json")}, tmp_path
    )
    sidecar = tmp_path / "provenance.json"
    assert json_path.exists() and md_path.exists() and sidecar.exists()
    loaded = RunProvenance.model_validate_json(sidecar.read_text(encoding="utf-8"))
    assert loaded.run_id == "run_a"
    assert loaded.report_digest == _report_digest(fusion)


def test_compare_refuses_to_overwrite_an_existing_sidecar(tmp_path: Path) -> None:
    fusion = _report("fusion", chunk="chunk_fusion")
    (tmp_path / "provenance.json").write_text("{}", encoding="utf-8")
    with pytest.raises(FileExistsError, match="immutable"):
        write_report(fusion, {"run_provenance": None}, tmp_path)
