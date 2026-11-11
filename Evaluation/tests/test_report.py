"""Negative and boundary branches for report building and writing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from Evaluation.dataset import Case, Qrel
from Evaluation.report import (
    Observation,
    _all_strings,
    _answer_digest,
    build_report,
    load_support_review,
    write_report,
)

from qa_contracts.evaluation import (
    EvaluationDataset,
    EvaluationEnvironment,
    EvaluationScope,
    FailureCategory,
    RetrievedEvidence,
    SkippedCase,
)

LOC = {"kind": "markdown_lines", "start_line": 1, "end_line": 2}
DIGEST = "sha256:" + "f" * 64


def _case(case_id: str = "c1", *, answerable: bool = True) -> Case:
    return Case.model_validate(
        {
            "case_id": case_id,
            "question": "如何安装？",
            "answerable": answerable,
            "required_kbs": ["kb1"] if answerable else [],
            "candidate_kbs": ["kb1"],
            "conversation_group": f"s-{case_id}",
            "source_documents": ["doc1"] if answerable else [],
            "split": "holdout",
            "language": "zh",
            "difficulty": "normal",
            "expected_selection": "resolved" if answerable else "no_match",
        }
    )


def _qrel(case_id: str = "c1") -> Qrel:
    return Qrel(
        case_id=case_id,
        kb_id="kb1",
        version_id="v1",
        revision_id="r1",
        chunk_id="chunk1",
        locator=LOC,
        document_key="doc1",
    )


def _evidence(chunk: str = "chunk1") -> RetrievedEvidence:
    return RetrievedEvidence(kb_id="kb1", version_id="v1", revision_id="r1", chunk_id=chunk)


def _report(observations: list[Observation], *, skipped=(), qrels=None):
    return build_report(
        "rep",
        EvaluationDataset(
            manifest_hash="a",
            cases_hash="b",
            split="holdout",
            licensed=True,
            case_count=len(observations) + len(skipped),
        ),
        EvaluationScope(published_versions={"kb1": "v1"}, mode="fusion"),
        EvaluationEnvironment(os="test", python="3.12"),
        observations,
        list(skipped),
        qrels if qrels is not None else [_qrel(o.case.case_id) for o in observations],
    )


def test_answer_digest_is_none_for_empty_text() -> None:
    assert _answer_digest("") is None
    assert _answer_digest("x").startswith("sha256:")


def test_result_modes_survive_reports_and_only_complete_answers_count(tmp_path: Path) -> None:
    modes = ["organized", "partial", "source_only", "refused"]
    observations = [
        Observation(
            case=_case(f"c{index}"), predicted_kbs=["kb1"], selection_status="resolved",
            retrieved=[_evidence()], answer_mode=mode, answer_status="completed",
            source_evidence=(_evidence("source"),), source_valid=(True,),
        )
        for index, mode in enumerate(modes)
    ]
    report, extras = _report(observations)
    assert extras["completed_answers"] == 1
    assert extras["refused_answerable_cases"] == 2
    assert extras["partial_answers"] == 1 and extras["source_only_answers"] == 1
    assert extras["false_refusal_rate"] == 0.5
    assert extras["source_mechanical_validity"] == 1.0
    assert extras["answer_mode_counts"] == dict.fromkeys(modes, 1)
    assert extras["answer_modes"] == {f"c{i}": mode for i, mode in enumerate(modes)}
    assert [row.refused for row in report.cases] == [False, False, True, True]
    assert all(
        f"answer_mode={mode}" in row.notes for row, mode in zip(report.cases, modes, strict=True)
    )
    assert all({row.chunk_id for row in case.retrieved} == {"chunk1", "source"}
               for case in report.cases)
    json_path, md_path = write_report(report, extras, tmp_path)
    saved = json.loads(json_path.read_text(encoding="utf-8"))
    assert "answer_mode=partial" in saved["cases"][1]["notes"]
    assert "source_only" in md_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("status", ["failed", "cancelled", "pending"])
def test_incomplete_execution_never_counts_as_a_completed_answer(status) -> None:
    report, extras = _report([Observation(
        case=_case(), predicted_kbs=["kb1"], selection_status="resolved", retrieved=[_evidence()],
        answer_mode="organized", answer_status=status, failure=FailureCategory.RUNTIME,
    )])
    assert extras["completed_answers"] == 0
    assert report.cases[0].failure_category == FailureCategory.RUNTIME


def test_all_strings_flattens_nested_values() -> None:
    assert "deep" in _all_strings({"a": [{"b": "deep"}, ("c", "more")]})
    assert _all_strings(42) == ""


def test_summarize_requires_positive_qrels() -> None:
    observation = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
    )
    with pytest.raises(ValueError, match="missing positive qrels"):
        _report([observation], qrels=[])


def test_build_report_rejects_a_citation_failure_without_evidence() -> None:
    observation = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[],
        failure=FailureCategory.CITATION,
    )
    with pytest.raises(ValueError, match="citation failure requires an evidence identity"):
        _report([observation])


def test_build_report_appends_cited_evidence_once() -> None:
    observation = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence("chunk1")],
        cited_evidence=(_evidence("chunk1"), _evidence("chunk2")),
        citation_valid=(True,),
    )
    report, _ = _report([observation])
    chunks = [item.chunk_id for item in report.cases[0].retrieved]
    assert chunks == ["chunk1", "chunk2"]


DATASET = {
    "manifest_hash": "sha256:" + "a" * 64,
    "cases_hash": "sha256:" + "b" * 64,
    "qrels_hash": "sha256:" + "c" * 64,
}


def _review(case_id: str = "c1", **changes: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "sentences": 2,
        "supported": 1,
        "answer_digest": None,
        "citations": [],
        "model_digests": [],
        "profile_revision": None,
    }
    entry.update(changes)
    return {
        "reviewed_by": "reviewer-a",
        "review_type": "independent_blind",
        "dataset": dict(DATASET),
        "cases": {case_id: entry},
    }


def _write_review(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "review.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _apply(observation: Observation, payload: object) -> list[Observation]:
    from Evaluation.report import apply_support_review as apply

    return apply(
        [observation],
        payload,
        dataset_manifest_hash=DATASET["manifest_hash"],
        dataset_cases_hash=DATASET["cases_hash"],
        dataset_qrels_hash=DATASET["qrels_hash"],
    )


def test_legacy_case_id_only_review_is_rejected(tmp_path: Path) -> None:
    path = _write_review(
        tmp_path, {"reviewed_by": "r", "cases": {"c1": {"sentences": 1, "supported": 1}}}
    )
    with pytest.raises(ValueError, match="review_type"):
        load_support_review(path)


def test_support_review_requires_dataset_identity_and_typed_counts(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="immutable dataset hashes"):
        load_support_review(
            _write_review(tmp_path, {**_review(), "dataset": {"manifest_hash": "sha256:x"}})
        )
    with pytest.raises(ValueError, match="must be integers"):
        load_support_review(_write_review(tmp_path, _review(sentences=True)))
    with pytest.raises(ValueError, match="cannot exceed"):
        load_support_review(_write_review(tmp_path, _review(sentences=1, supported=2)))
    with pytest.raises(ValueError, match="invalid citation identity"):
        load_support_review(_write_review(tmp_path, _review(citations=[["kb", "v", "r"]])))
    assert load_support_review(_write_review(tmp_path, _review()))["cases"]["c1"]["sentences"] == 2


def test_support_review_scores_a_matching_run(tmp_path: Path) -> None:
    observation = Observation(
        case=_case("c1"),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
        answer_digest=_answer_digest("答案"),
    )
    payload = _review(
        answer_digest=observation.answer_digest,
        citations=[],
        model_digests=[],
        profile_revision=None,
    )
    reviewed = _apply(observation, payload)
    assert (reviewed[0].human_reviewed_citations, reviewed[0].human_supported_citations) == (2, 1)


def test_support_review_cannot_be_reused_after_the_answer_changes() -> None:
    observation = Observation(
        case=_case("c1"),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
        answer_digest=_answer_digest("新答案"),
    )
    payload = _review(answer_digest=_answer_digest("旧答案"), citations=[])
    with pytest.raises(ValueError, match="identity changed"):
        _apply(observation, payload)
    wrong_dataset = {
        **_review(citations=[]),
        "dataset": {**DATASET, "cases_hash": "sha256:" + "d" * 64},
    }
    with pytest.raises(ValueError, match="dataset identity differs"):
        _apply(observation, wrong_dataset)


def test_support_review_cannot_be_reused_after_the_model_changes() -> None:
    observation = Observation(
        case=_case("c1"),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
        model_digests=(DIGEST,),
    )
    payload = _review(citations=[], model_digests=["sha256:" + "e" * 64])
    with pytest.raises(ValueError, match="identity changed"):
        _apply(observation, payload)


def test_write_report_rejects_quotes_and_live_without_license() -> None:
    observation = Observation(
        case=_case("c1"),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[
            RetrievedEvidence(
                kb_id="kb1",
                version_id="v1",
                revision_id="r1",
                chunk_id="chunk1",
                quote="copied passage",
            )
        ],
    )
    report, extras = _report([observation])
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        with pytest.raises(ValueError, match="copied source excerpts"):
            write_report(report, extras, Path(directory))


def test_write_report_rejects_live_without_license(tmp_path: Path) -> None:
    observation = Observation(
        case=_case("c1"),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
    )
    report, extras = _report([observation])
    unlicensed_live = report.model_copy(
        update={
            "dataset": report.dataset.model_copy(update={"licensed": False}),
            "environment": report.environment.model_copy(update={"live": True}),
        }
    )
    with pytest.raises(ValueError, match="live report requires approved corpus"):
        write_report(unlicensed_live, extras, tmp_path)


def test_write_report_enforces_model_identity_rules(tmp_path: Path) -> None:
    observation = Observation(
        case=_case("c1"),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
    )
    report, extras = _report([observation])
    live = report.model_copy(
        update={"environment": report.environment.model_copy(update={"live": True})}
    )

    with pytest.raises(ValueError, match="verified immutable model identities"):
        write_report(live, {"model_identity_status": "unresolved/failed"}, tmp_path / "a")
    with pytest.raises(ValueError, match="must pin its model digests"):
        write_report(live, {"model_identity_status": "resolved"}, tmp_path / "b")
    # A run with no model call may not claim digests; a clean one is writable.
    sql = report.model_copy(update={"scope": report.scope.model_copy(update={"model_digests": []})})
    not_invoked, _ = write_report(
        sql.model_copy(update={"environment": sql.environment.model_copy(update={"live": True})}),
        {"model_identity_status": "not_invoked"},
        tmp_path / "c",
    )
    assert not_invoked.exists()
    pinned = report.model_copy(
        update={"scope": report.scope.model_copy(update={"model_digests": ["sha256:" + "d" * 64]})}
    )
    with pytest.raises(ValueError, match="cannot pin model digests"):
        write_report(
            pinned.model_copy(
                update={"environment": pinned.environment.model_copy(update={"live": True})}
            ),
            {"model_identity_status": "not_invoked"},
            tmp_path / "d",
        )


def test_write_report_is_immutable_and_reports_skips(tmp_path: Path) -> None:
    observation = Observation(
        case=_case("c1"),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
    )
    skipped = SkippedCase(case_id="c2", reason="budget", blocked_by="budget")
    report, extras = _report([observation], skipped=[skipped])
    json_path, md_path = write_report(report, extras, tmp_path)
    assert "blocked (budget)" in md_path.read_text(encoding="utf-8")
    with pytest.raises(FileExistsError, match="immutable"):
        write_report(report, extras, tmp_path)
    assert json.loads(json_path.read_text(encoding="utf-8"))["skipped"][0]["case_id"] == "c2"
