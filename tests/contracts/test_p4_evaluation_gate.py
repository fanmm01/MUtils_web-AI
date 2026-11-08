"""P4 Contract Gate: evaluation report schema and its negative cases."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from qa_contracts.evaluation import (
    EvaluationCaseResult,
    EvaluationDataset,
    EvaluationEnvironment,
    EvaluationReport,
    EvaluationScope,
    EvaluationSummary,
    FailureCategory,
    RecallAtK,
    RetrievedEvidence,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "Evaluation/fixtures/report.example.json"


def _report(**changes: object) -> dict[str, object]:
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    payload.update(changes)
    return payload


def test_example_report_validates_offline() -> None:
    report = EvaluationReport.model_validate(
        json.loads(FIXTURE.read_text(encoding="utf-8"))
    )
    assert report.report_version == 1
    assert report.dataset.case_count == len(report.cases) + len(report.skipped)
    assert report.summary.positive_recall[0].value == 1.0
    assert report.environment.live is False


def test_case_count_must_cover_executed_and_skipped() -> None:
    payload = _report()
    payload["dataset"]["case_count"] = 3  # type: ignore[index]
    with pytest.raises(ValidationError, match="executed plus skipped"):
        EvaluationReport.model_validate(payload)


def test_summary_must_cover_every_executed_case() -> None:
    payload = _report()
    payload["summary"]["answered_cases"] = 0  # type: ignore[index]
    with pytest.raises(ValidationError, match="every executed case"):
        EvaluationReport.model_validate(payload)


def test_case_id_cannot_appear_twice() -> None:
    payload = _report()
    payload["skipped"] = [
        {"case_id": "case_answerable_1", "reason": "budget", "blocked_by": "budget"}
    ]
    payload["dataset"]["case_count"] = 3  # type: ignore[index]
    with pytest.raises(ValidationError, match="only once"):
        EvaluationReport.model_validate(payload)


def test_unanswerable_cases_are_not_positive_recall() -> None:
    """The schema separates the refusal denominator from answered cases."""
    summary = EvaluationSummary(
        answered_cases=1,
        unanswerable_cases=1,
        positive_recall=[RecallAtK(k=10, value=0.9)],
        refusal_accuracy=1.0,
    )
    assert summary.answered_cases == 1
    assert summary.refusal_accuracy == 1.0


def test_retrieved_evidence_records_identity_not_copied_text() -> None:
    evidence = RetrievedEvidence(
        kb_id="kb", version_id="v1", revision_id="r1", chunk_id="c1",
        locator="a.md#L1-L2",
    )
    assert evidence.quote is None
    assert evidence.locator
    with pytest.raises(ValidationError):
        RetrievedEvidence(
            kb_id="kb", version_id="v1", revision_id="r1", chunk_id="c1",
            quote="x" * 2001,
        )


def test_failure_categories_are_stable_and_exhaustive() -> None:
    assert {item.value for item in FailureCategory} == {
        "none", "routing", "keyword_recall", "vector_recall", "fusion", "rerank",
        "generation", "support", "citation", "refusal", "runtime", "authorization",
    }


def test_report_has_no_secret_or_host_path_fields() -> None:
    schema = EvaluationReport.model_json_schema()
    property_names: set[str] = set()

    def collect(node: object) -> None:
        if isinstance(node, dict):
            properties = node.get("properties")
            if isinstance(properties, dict):
                property_names.update(str(name).lower() for name in properties)
            for value in node.values():
                collect(value)
        elif isinstance(node, list):
            for value in node:
                collect(value)

    collect(schema["properties"])
    for forbidden in ("api_key", "password", "token", "credential"):
        assert not any(forbidden in name for name in property_names), forbidden
    # No absolute-path field is accepted in place of an identity.
    assert not any(name.endswith("_path") for name in property_names)


def test_scope_pins_versions_and_models() -> None:
    scope = EvaluationScope(
        published_versions={"kb": "v1"},
        embedding_fingerprints=["fp"],
        profile_revisions=["rev"],
        model_digests=["sha256:" + "a" * 64],
        mode="fusion_rerank",
    )
    assert scope.published_versions["kb"] == "v1"
    assert scope.mode == "fusion_rerank"


def test_citation_failure_requires_retrieved_evidence() -> None:
    with pytest.raises(ValidationError, match="retrieved evidence"):
        EvaluationCaseResult(
            case_id="c1",
            question="q",
            answerable=True,
            retrieved=[],
            failure_category=FailureCategory.CITATION,
        )


def test_environment_and_dataset_are_required() -> None:
    fields = set(EvaluationReport.model_fields)
    assert {"dataset", "scope", "environment", "summary"} <= fields
    assert "manifest_hash" in EvaluationDataset.model_fields
    assert "case_count" in EvaluationDataset.model_fields
    assert "live" in EvaluationEnvironment.model_fields
