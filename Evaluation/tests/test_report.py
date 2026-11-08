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
    _run_fingerprint,
    apply_support_review,
    build_report,
    compare_ablations,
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


def test_support_review_rejects_malformed_shapes(tmp_path: Path) -> None:
    path = tmp_path / "review.json"
    path.write_text(json.dumps({"reviewed_by": "r", "cases": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="cases mapping"):
        load_support_review(path)

    path.write_text(json.dumps({"reviewed_by": "r", "cases": {"c1": 5}}), encoding="utf-8")
    with pytest.raises(ValueError, match="must be an object"):
        load_support_review(path)

    path.write_text(
        json.dumps({"reviewed_by": "r", "cases": {"c1": {"sentences": "x", "supported": 1}}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="must be integers"):
        load_support_review(path)

    path.write_text(
        json.dumps({"reviewed_by": "r", "cases": {"c1": {"sentences": 1, "supported": -1}}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot exceed"):
        load_support_review(path)

    path.write_text(
        json.dumps({"reviewed_by": "r", "cases": {"c1": {"sentences": -1, "supported": 0}}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot exceed"):
        load_support_review(path)

    # Zero-sentence entries are legal (a refused case has nothing to review).
    path.write_text(
        json.dumps({"reviewed_by": "r", "cases": {"c1": {"sentences": 0, "supported": 0}}}),
        encoding="utf-8",
    )
    assert load_support_review(path) == {"c1": (0, 0)}


def test_apply_support_review_leaves_unlisted_cases_unreviewed() -> None:
    observation = Observation(
        case=_case("c1"),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence()],
    )
    reviewed = apply_support_review([observation], {"c1": (4, 3)})
    assert (reviewed[0].human_reviewed_citations, reviewed[0].human_supported_citations) == (4, 3)
    untouched = apply_support_review([observation], {})
    assert untouched[0].human_reviewed_citations == 0


def _pair(mode_b: str = "fusion", *, chunk_b: str = "chunk_b"):
    first = Observation(
        case=_case("c1"),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence("chunk_a")],
    )
    second = Observation(
        case=_case("c1"),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence(chunk_b)],
    )
    a, _ = _report([first])
    b, _ = _report([second])
    a = a.model_copy(update={"scope": a.scope.model_copy(update={"mode": "keyword"})})
    b = b.model_copy(update={"scope": b.scope.model_copy(update={"mode": mode_b})})
    return a, b


def test_compare_rejects_split_version_digest_and_profile_mismatches() -> None:
    a, b = _pair()
    with pytest.raises(ValueError, match="same split"):
        compare_ablations(
            [a, b.model_copy(update={"dataset": b.dataset.model_copy(update={"split": "tuning"})})]
        )
    with pytest.raises(ValueError, match="identical published versions"):
        compare_ablations(
            [
                a,
                b.model_copy(
                    update={
                        "scope": b.scope.model_copy(update={"published_versions": {"kb1": "v2"}})
                    }
                ),
            ]
        )
    with pytest.raises(ValueError, match="identical model digests"):
        compare_ablations(
            [
                a,
                b.model_copy(
                    update={
                        "scope": b.scope.model_copy(
                            update={"model_digests": ["sha256:" + "c" * 64]}
                        )
                    }
                ),
            ]
        )
    with pytest.raises(ValueError, match="identical profile revisions"):
        compare_ablations(
            [
                a,
                b.model_copy(
                    update={"scope": b.scope.model_copy(update={"profile_revisions": ["p"]})}
                ),
            ]
        )


def test_run_fingerprint_changes_with_evidence_and_answers() -> None:
    first = Observation(
        case=_case("c1"),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence("chunk_a")],
        answer_digest=_answer_digest("one"),
    )
    second = Observation(
        case=_case("c1"),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[_evidence("chunk_b")],
        answer_digest=_answer_digest("two"),
    )
    report_a, _ = _report([first])
    report_b, _ = _report([second])
    assert _run_fingerprint(report_a) != _run_fingerprint(report_b)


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
