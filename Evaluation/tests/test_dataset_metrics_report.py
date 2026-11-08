from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from Evaluation.dataset import Case, Document, Manifest, Qrel, split_by_group, validate_labels
from Evaluation.metrics import (
    latency_quantiles,
    mrr_at_k,
    ndcg_at_k,
    precision_at_k,
    recall_at_k,
    refusal_metrics,
    selection_precision_recall,
)
from Evaluation.report import Observation, build_report, compare_ablations, write_report
from pydantic import ValidationError

from qa_contracts.evaluation import (
    EvaluationDataset,
    EvaluationEnvironment,
    EvaluationScope,
    FailureCategory,
    RetrievedEvidence,
)


def _case(**overrides: object) -> Case:
    data = {
        "case_id": "c1",
        "question": "产品如何安装？",
        "answerable": True,
        "required_kbs": ["kb1"],
        "candidate_kbs": ["kb1", "kb2"],
        "conversation_group": "session-1",
        "source_documents": ["doc1"],
        "split": "tuning",
        "language": "zh",
        "difficulty": "normal",
        "expected_selection": "resolved",
    }
    data.update(overrides)
    return Case.model_validate(data)


def _manifest(**overrides: object) -> Manifest:
    data = {
        "corpus_id": "licensed-fixture",
        "license_approved": True,
        "documents": [
            {
                "document_key": "doc1",
                "kb_id": "kb1",
                "path": "docs/install.md",
                "sha256": "a" * 64,
                "format": "md",
                "version_id": "ver1",
                "license": "authorized test fixture",
                "group": "source-group-1",
            },
            {
                "document_key": "doc2",
                "kb_id": "kb2",
                "path": "docs/faq.md",
                "sha256": "b" * 64,
                "format": "md",
                "version_id": "ver2",
                "license": "authorized test fixture",
                "group": "source-group-2",
            },
        ],
    }
    data.update(overrides)
    return Manifest.model_validate(data)


def _qrel(**overrides: object) -> Qrel:
    data = {
        "case_id": "c1",
        "kb_id": "kb1",
        "version_id": "ver1",
        "revision_id": "rev1",
        "chunk_id": "chunk1",
        "locator": {"kind": "markdown_lines", "start_line": 1, "end_line": 2},
        "document_key": "doc1",
    }
    data.update(overrides)
    return Qrel.model_validate(data)


def test_dataset_rejects_unauthorized_and_path_escape() -> None:
    raw = _manifest().model_dump()
    raw["license_approved"] = False
    with pytest.raises(ValidationError, match="approved corpus license"):
        Manifest.model_validate(raw)
    with pytest.raises(ValidationError, match="relative POSIX"):
        Document.model_validate(
            {
                "document_key": "d",
                "kb_id": "k",
                "path": "../private.txt",
                "sha256": "a" * 64,
                "format": "txt",
                "version_id": "v",
                "license": "test",
                "group": "g",
            }
        )


def test_validation_rejects_duplicates_unknown_source_and_wrong_qrel_version() -> None:
    case = _case()
    manifest = _manifest()
    with pytest.raises(ValueError, match="duplicate case_id"):
        validate_labels([case, case], manifest, [_qrel()])
    with pytest.raises(ValueError, match="unknown case or document"):
        validate_labels([case], manifest, [_qrel(document_key="missing")])
    with pytest.raises(ValueError, match="version differs"):
        validate_labels([case], manifest, [_qrel(version_id="ver2")])


def test_validation_rejects_required_kb_outside_candidate_scope() -> None:
    case = _case(candidate_kbs=["kb2"])
    with pytest.raises(ValueError, match="outside candidate list"):
        validate_labels([case], _manifest(), [_qrel()])


def test_split_rejects_source_and_conversation_group_leakage() -> None:
    first = _case()
    second = _case(case_id="c2", split="holdout", conversation_group="session-2")
    with pytest.raises(ValueError, match="split leakage: source"):
        split_by_group([first, second], _manifest())
    separate = _manifest(
        documents=[
            _manifest().documents[0].model_copy(update={"group": "other-source"}),
            _manifest().documents[1],
        ]
    )
    second = _case(case_id="c2", split="holdout", source_documents=["doc2"])
    with pytest.raises(ValueError, match="split leakage: session"):
        split_by_group([first, second], separate)


def test_labels_require_every_required_kb_to_have_sources_and_qrels() -> None:
    case = _case(required_kbs=["kb1", "kb2"], source_documents=["doc1"])
    with pytest.raises(ValueError, match="source/required KB mismatch"):
        validate_labels([case], _manifest(), [_qrel()])


def test_metrics_use_fixed_k_and_deduplicate_before_ranking() -> None:
    relevant = ("kb1", "ver1", "rev1", "chunk1")
    irrelevant = ("kb1", "ver1", "rev1", "other")
    run = [irrelevant, irrelevant, relevant]
    assert precision_at_k(run, {relevant}, 4) == 0.25
    assert recall_at_k(run, {relevant}, 10) == 1
    assert mrr_at_k([(run, {relevant})], 10) == 0.5
    assert ndcg_at_k([(run, {relevant})], 10) == pytest.approx(1 / math.log2(3))
    with pytest.raises(ValueError, match="nonempty qrels"):
        recall_at_k(run, set(), 10)


def test_metrics_separate_unanswerable_refusal_and_required_kb_recall() -> None:
    assert refusal_metrics([True, False], [False, True]) == {
        "refusal_accuracy": 1.0,
        "false_answer_rate": 0.0,
        "false_refusal_rate": 0.0,
    }
    assert selection_precision_recall(["kb1", "kb2"], ["kb1"]) == (0.5, 1.0)
    assert latency_quantiles([1.0, 2.0, 3.0]) == (2.0, 2.9)
    assert latency_quantiles([]) == (None, None)
    with pytest.raises(ValueError, match="finite nonnegative"):
        latency_quantiles([float("nan")])


def test_metrics_reject_invalid_denominators_and_unmatched_labels() -> None:
    with pytest.raises(ValueError, match="k must be positive"):
        precision_at_k([], set(), 0)
    with pytest.raises(ValueError, match="matched nonempty"):
        from Evaluation.metrics import routing_abstention_accuracy

        routing_abstention_accuracy([], [])
    with pytest.raises(ValueError, match="align"):
        refusal_metrics([True], [])


def test_report_records_case_failure_scope_and_human_review_gap(tmp_path: Path) -> None:
    case = _case()
    row = Observation(
        case=case,
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[
            RetrievedEvidence(
                kb_id="kb1",
                version_id="ver1",
                revision_id="rev1",
                chunk_id="chunk1",
                locator='{"kind":"markdown_lines","start_line":1,"end_line":2}',
                score=0.9,
            )
        ],
        latency_ms=12.5,
        failure=FailureCategory.SUPPORT,
        notes="human factual-support review pending",
    )
    report, extras = build_report(
        "rep1",
        EvaluationDataset(
            manifest_hash="sha256:a",
            cases_hash="sha256:b",
            qrels_hash="sha256:c",
            split="tuning",
            licensed=True,
            case_count=1,
        ),
        EvaluationScope(published_versions={"kb1": "ver1"}, mode="keyword"),
        EvaluationEnvironment(os="fixture", python="3.12", live=False),
        [row],
        [],
        [_qrel()],
    )
    assert report.cases[0].failure_category == FailureCategory.SUPPORT
    assert extras["quality_gate"] == "pending human support review"
    json_path, md_path = write_report(report, extras, tmp_path)
    emitted = json.loads(json_path.read_text(encoding="utf-8"))
    assert emitted["dataset"]["licensed"] is True
    assert "chunk1" in md_path.read_text(encoding="utf-8")


def test_report_writer_rejects_copied_corpus_text(tmp_path: Path) -> None:
    case = _case()
    row = Observation(
        case=case,
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[
            RetrievedEvidence(
                kb_id="kb1",
                version_id="ver1",
                revision_id="rev1",
                chunk_id="chunk1",
                quote="source passage",
            )
        ],
    )
    report, extras = build_report(
        "rep1",
        EvaluationDataset(
            manifest_hash="a", cases_hash="b", split="smoke", licensed=True, case_count=1
        ),
        EvaluationScope(mode="keyword"),
        EvaluationEnvironment(os="test", python="3.12"),
        [row],
        [],
        [_qrel()],
    )
    with pytest.raises(ValueError, match="copied source excerpts"):
        write_report(report, extras, tmp_path)


def test_report_writer_rejects_sensitive_extra_keys(tmp_path: Path) -> None:
    report, _ = build_report(
        "rep1",
        EvaluationDataset(
            manifest_hash="a", cases_hash="b", split="smoke", licensed=True, case_count=0
        ),
        EvaluationScope(mode="keyword"),
        EvaluationEnvironment(os="test", python="3.12"),
        [],
        [],
        [],
    )
    with pytest.raises(ValueError, match="unsafe report field"):
        write_report(report, {"api_key": "secret"}, tmp_path)


def _empty_report(
    mode: str, *, recall: float = 0.9, cases_hash: str = "b", chunk_id: str = "chunk1"
) -> object:
    evidence = RetrievedEvidence(
        kb_id="kb1", version_id="ver1", revision_id="rev1", chunk_id=chunk_id
    )
    observation = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[evidence],
    )
    report, _ = build_report(
        f"rep-{mode}",
        EvaluationDataset(
            manifest_hash="a", cases_hash=cases_hash, split="holdout", licensed=True, case_count=1
        ),
        EvaluationScope(
            published_versions={"kb1": "ver1"},
            model_digests=["sha256:" + "a" * 64],
            mode=mode,
        ),
        EvaluationEnvironment(os="test", python="3.12"),
        [observation],
        [],
        [_qrel()],
    )
    return report.model_copy(
        update={
            "summary": report.summary.model_copy(
                update={
                    "positive_recall": [
                        report.summary.positive_recall[0].model_copy(update={"value": recall})
                    ]
                }
            )
        }
    )


def test_ablation_comparison_requires_one_variable_difference() -> None:
    keyword = _empty_report("keyword", recall=0.8, chunk_id="chunk_kw")
    fusion = _empty_report("fusion", recall=0.95, chunk_id="chunk_fusion")
    result = compare_ablations([keyword, fusion])
    assert result["runs"]["fusion"]["recall_at_10"] == 0.95
    assert result["deltas_vs"] == "keyword"
    assert result["run_fingerprints"]["keyword"] != result["run_fingerprints"]["fusion"]
    with pytest.raises(ValueError, match="distinct retrieval mode"):
        compare_ablations([keyword, keyword])
    changed = _empty_report("fusion_rerank", cases_hash="different", chunk_id="chunk_rr")
    with pytest.raises(ValueError, match="identical dataset"):
        compare_ablations([keyword, changed])
    with pytest.raises(ValueError, match="at least two"):
        compare_ablations([keyword])


def test_ablation_rejects_a_relabelled_copy_of_one_run() -> None:
    """Changing only ``scope.mode`` must not manufacture a second ablation arm."""
    keyword = _empty_report("keyword", chunk_id="chunk_same")
    relabelled = keyword.model_copy(
        update={"scope": keyword.scope.model_copy(update={"mode": "fusion"})}
    )
    with pytest.raises(ValueError, match="relabelled report is not a run"):
        compare_ablations([keyword, relabelled])
