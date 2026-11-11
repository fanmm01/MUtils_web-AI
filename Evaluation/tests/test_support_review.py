from __future__ import annotations

import json
from pathlib import Path

import pytest
from Evaluation.dataset import Case, Qrel
from Evaluation.report import (
    Observation,
    _answer_digest,
    build_report,
    load_support_review,
    write_report,
)

from qa_contracts.evaluation import (
    EvaluationDataset,
    EvaluationEnvironment,
    EvaluationScope,
    RetrievedEvidence,
)


def _case(case_id: str = "c1", *, answerable: bool = True) -> Case:
    return Case.model_validate(
        {
            "case_id": case_id,
            "question": "如何安装？",
            "answerable": answerable,
            "required_kbs": ["kb1"] if answerable else [],
            "candidate_kbs": ["kb1"],
            "conversation_group": f"session-{case_id}",
            "source_documents": ["doc1"] if answerable else [],
            "split": "holdout",
            "language": "zh",
            "difficulty": "normal",
            "expected_selection": "resolved" if answerable else "no_match",
        }
    )


def _qrel() -> Qrel:
    return Qrel(
        case_id="c1",
        kb_id="kb1",
        version_id="ver1",
        revision_id="rev1",
        chunk_id="chunk1",
        locator={"kind": "markdown_lines", "start_line": 1, "end_line": 2},
        document_key="doc1",
    )


def _evidence() -> RetrievedEvidence:
    return RetrievedEvidence(kb_id="kb1", version_id="ver1", revision_id="rev1", chunk_id="chunk1")


def _report(observations: list[Observation]):
    return build_report(
        "rep",
        EvaluationDataset(
            manifest_hash="a",
            cases_hash="b",
            split="holdout",
            licensed=True,
            case_count=len(observations),
        ),
        EvaluationScope(published_versions={"kb1": "ver1"}, mode="fusion"),
        EvaluationEnvironment(os="test", python="3.12"),
        observations,
        [],
        [_qrel()] if any(o.case.answerable for o in observations) else [],
    )


DATASET = {
    "manifest_hash": "sha256:" + "a" * 64,
    "cases_hash": "sha256:" + "b" * 64,
    "qrels_hash": "sha256:" + "c" * 64,
}


def _review(**entry_changes: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "sentences": 2,
        "supported": 1,
        "answer_digest": None,
        "citations": [],
        "model_digests": [],
        "profile_revision": None,
    }
    entry.update(entry_changes)
    return {
        "reviewed_by": "reviewer-a",
        "review_type": "independent_blind",
        "dataset": dict(DATASET),
        "cases": {"c1": entry},
    }


def test_support_review_must_name_reviewer_and_bounded_counts(tmp_path: Path) -> None:
    path = tmp_path / "review.json"
    path.write_text(json.dumps({"cases": {"c1": {"sentences": 2, "supported": 2}}}))
    with pytest.raises(ValueError, match="name the reviewer"):
        load_support_review(path)
    path.write_text(
        json.dumps(
            {
                **_review(),
                "reviewed_by": "r",
                "cases": {
                    "c1": {
                        "sentences": 2,
                        "supported": 3,
                        "citations": [],
                        "model_digests": [],
                    }
                },
            }
        )
    )
    with pytest.raises(ValueError, match="cannot exceed"):
        load_support_review(path)


def test_support_review_rejects_unexecuted_cases_and_attaches_counts() -> None:
    from Evaluation.report import apply_support_review as apply

    observation = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
        answer_digest=_answer_digest("答"),
    )
    kwargs = {
        "dataset_manifest_hash": DATASET["manifest_hash"],
        "dataset_cases_hash": DATASET["cases_hash"],
        "dataset_qrels_hash": DATASET["qrels_hash"],
    }
    ghost = _review()
    ghost["cases"] = {"ghost": dict(_review()["cases"]["c1"])}
    with pytest.raises(ValueError, match="unexecuted cases"):
        apply([observation], ghost, **kwargs)
    reviewed = apply([observation], _review(answer_digest=observation.answer_digest), **kwargs)
    assert reviewed[0].human_reviewed_citations == 2
    assert reviewed[0].human_supported_citations == 1
    assert reviewed[0].human_review_type == "independent_blind"


def test_unreviewed_run_reports_zero_review_and_pending_gate() -> None:
    observation = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
    )
    report, extras = _report([observation])
    assert extras["human_citation_reviews"] == 0
    assert extras["human_support_review_rate"] is None
    assert extras["quality_gate"] == "pending human support review"
    assert extras["threshold_status"].startswith("not accepted")


def test_reviewed_run_reports_the_recorded_rate() -> None:
    reviewed = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
        citation_valid=(True,),
        human_reviewed_citations=2,
        human_supported_citations=1,
    )
    report, extras = _report([reviewed])
    assert extras["human_citation_reviews"] == 2
    assert extras["human_support_review_rate"] == 0.5


def test_report_records_answer_identity_not_prose(tmp_path: Path) -> None:
    """The DTO has no answer-text field; prose must never reach the report."""
    text = "逐字语料正文"
    observation = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
        answer_digest=_answer_digest(text),
        answer_chars=len(text),
        citation_valid=(True,),
    )
    report, extras = _report([observation])
    json_path, _ = write_report(report, extras, tmp_path)
    emitted = json.loads(json_path.read_text(encoding="utf-8"))
    case = emitted["cases"][0]
    assert "answer_text" not in case
    assert case["answer_digest"].startswith("sha256:")
    assert case["answer_chars"] == len(text)
    assert text not in json_path.read_text(encoding="utf-8")


def test_new_answer_records_a_distinct_digest(tmp_path: Path) -> None:
    first = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
        answer_digest=_answer_digest("第一版回答"),
        answer_chars=5,
        citation_valid=(True,),
    )
    second = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
        answer_digest=_answer_digest("第二版回答"),
        answer_chars=5,
        citation_valid=(True,),
    )
    first_report, _ = _report([first])
    second_report, _ = _report([second])
    assert first_report.cases[0].answer_digest != second_report.cases[0].answer_digest


def test_report_rejects_secrets_in_free_text_values(tmp_path: Path) -> None:
    observation = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
        notes="Authorization: Bearer super-secret-token",
    )
    report, extras = _report([observation])
    with pytest.raises(ValueError, match="credential-like secret"):
        write_report(report, extras, tmp_path)
    assert not (tmp_path / "report.json").exists()
    assert not (tmp_path / "report.md").exists()
    assert not (tmp_path / "provenance.json").exists()


def test_refused_only_live_run_is_writable() -> None:
    """No model call means no model claim; it must not block a refusal report."""
    observation = Observation(
        case=_case(answerable=False),
        predicted_kbs=[],
        selection_status="no_match",
        retrieved=[],
        refused=True,
    )
    report, extras = build_report(
        "rep",
        EvaluationDataset(
            manifest_hash="a", cases_hash="b", split="holdout", licensed=True, case_count=1
        ),
        EvaluationScope(published_versions={"kb1": "ver1"}, mode="fusion"),
        EvaluationEnvironment(os="test", python="3.12", live=True),
        [observation],
        [],
        [],
    )
    report.summary.unanswerable_cases = 1
    extras["model_identity_status"] = "not_invoked"
    assert extras["completed_answers"] == 0
    assert extras["refused_answerable_cases"] == 0
