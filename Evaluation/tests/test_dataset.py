"""Branch coverage for dataset label validation and split leakage."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from Evaluation.dataset import (
    Case,
    Document,
    Manifest,
    Qrel,
    load_cases,
    load_manifest,
    load_qrels,
    split_by_group,
    validate_labels,
)
from pydantic import ValidationError

LOC = {"kind": "markdown_lines", "start_line": 1, "end_line": 2}


def _doc(key: str = "doc1", **changes: object) -> dict[str, object]:
    data: dict[str, object] = {
        "document_key": key,
        "kb_id": "kb1",
        "path": f"docs/{key}.md",
        "sha256": "a" * 64,
        "format": "md",
        "version_id": "v1",
        "license": "test license",
        "group": "g1",
    }
    data.update(changes)
    return data


def _manifest(*documents: dict[str, object]) -> Manifest:
    return Manifest.model_validate(
        {"corpus_id": "c", "license_approved": True, "documents": list(documents) or [_doc()]}
    )


def _case(**changes: object) -> Case:
    data: dict[str, object] = {
        "case_id": "c1",
        "question": "q",
        "answerable": True,
        "required_kbs": ["kb1"],
        "candidate_kbs": ["kb1"],
        "conversation_group": "s1",
        "source_documents": ["doc1"],
        "split": "holdout",
        "language": "zh",
        "difficulty": "normal",
        "expected_selection": "resolved",
    }
    data.update(changes)
    return Case.model_validate(data)


def _qrel(**changes: object) -> Qrel:
    data = {
        "case_id": "c1",
        "kb_id": "kb1",
        "version_id": "v1",
        "revision_id": "r1",
        "chunk_id": "chunk1",
        "locator": LOC,
        "document_key": "doc1",
    }
    data.update(changes)
    return Qrel.model_validate(data)


def test_document_rejects_blank_license_and_unsupported_format() -> None:
    with pytest.raises(ValidationError, match="license must be explicit"):
        Document.model_validate(_doc(license="   "))
    with pytest.raises(ValidationError, match="unsupported document format"):
        Document.model_validate(_doc(format="rtf", path="docs/doc1.rtf"))
    with pytest.raises(ValidationError, match="format must match"):
        Document.model_validate(_doc(format="txt"))


@pytest.mark.parametrize("path", ["C:/abs/a.md", "../a.md", "docs\\a.md"])
def test_document_rejects_unsafe_paths(path: str) -> None:
    with pytest.raises(ValidationError, match="relative POSIX path"):
        Document.model_validate(_doc(path=path))


def test_manifest_rejects_duplicates() -> None:
    with pytest.raises(ValidationError, match="duplicate document_key"):
        _manifest(_doc("doc1"), _doc("doc1", path="docs/other.md"))
    with pytest.raises(ValidationError, match="duplicate document path"):
        _manifest(_doc("doc1"), _doc("doc2", path="docs/doc1.md"))


def test_case_rejects_duplicate_and_inconsistent_labels() -> None:
    with pytest.raises(ValidationError, match="duplicate required_kbs"):
        _case(required_kbs=["kb1", "kb1"])
    with pytest.raises(ValidationError, match="duplicate candidate_kbs"):
        _case(candidate_kbs=["kb1", "kb1"])
    with pytest.raises(ValidationError, match="requires sources and required_kbs"):
        _case(source_documents=[])
    with pytest.raises(ValidationError, match="cannot require a KB"):
        _case(answerable=False, required_kbs=["kb1"], expected_selection="no_match")
    with pytest.raises(ValidationError, match="must have resolved selection"):
        _case(expected_selection="no_match")


def test_qrel_identity_is_the_immutable_four_tuple() -> None:
    assert _qrel().identity == ("kb1", "v1", "r1", "chunk1")


def test_loaders_read_files_and_reject_bad_qrels(tmp_path: Path) -> None:
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps({"corpus_id": "c", "license_approved": True, "documents": [_doc()]}),
        encoding="utf-8",
    )
    cases_path = tmp_path / "cases.jsonl"
    cases_path.write_text(
        json.dumps(_case().model_dump(mode="json"), ensure_ascii=False) + "\n\n",
        encoding="utf-8",
    )
    qrels_path = tmp_path / "qrels.json"
    qrels_path.write_text(json.dumps([_qrel().model_dump(mode="json")]), encoding="utf-8")

    assert load_manifest(manifest_path).corpus_id == "c"
    assert len(load_cases(cases_path)) == 1
    assert load_qrels(qrels_path)[0].chunk_id == "chunk1"

    qrels_path.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
    with pytest.raises(ValueError, match="qrels must be an array"):
        load_qrels(qrels_path)


def test_validate_rejects_empty_cases_and_unapproved_manifest() -> None:
    with pytest.raises(ValueError, match="empty evaluation dataset"):
        validate_labels([], _manifest(), [])
    manifest = _manifest().model_copy(update={"license_approved": False})
    with pytest.raises(ValueError, match="license is not approved"):
        validate_labels([_case()], manifest, [_qrel()])


def test_validate_rejects_duplicate_case_ids() -> None:
    with pytest.raises(ValueError, match="duplicate case_id"):
        validate_labels([_case(), _case()], _manifest(), [_qrel()])


def test_validate_rejects_duplicate_source_documents() -> None:
    with pytest.raises(ValueError, match="duplicate source document"):
        validate_labels([_case(source_documents=["doc1", "doc1"])], _manifest(), [_qrel()])


def test_validate_rejects_unknown_source_document() -> None:
    with pytest.raises(ValueError, match="unknown source document"):
        validate_labels([_case(source_documents=["ghost"])], _manifest(), [_qrel()])


def test_validate_rejects_source_kb_mismatch() -> None:
    # Source document lives in kb2; the case requires kb1.
    manifest = _manifest(_doc("doc1", kb_id="kb2"))
    case = _case(required_kbs=["kb1"], candidate_kbs=["kb1", "kb2"])
    qrel = _qrel(kb_id="kb2")
    with pytest.raises(ValueError, match="source/required KB mismatch"):
        validate_labels([case], manifest, [qrel])


def test_validate_rejects_missing_qrel_for_a_required_kb() -> None:
    with pytest.raises(ValueError, match="missing qrel for required KB"):
        validate_labels([_case()], _manifest(), [])


def test_validate_rejects_qrels_on_an_unanswerable_case() -> None:
    case = _case(
        answerable=False,
        required_kbs=[],
        source_documents=[],
        expected_selection="no_match",
    )
    with pytest.raises(ValueError, match="unanswerable case has qrels"):
        validate_labels([case], _manifest(), [_qrel()])


def test_validate_rejects_a_qrel_outside_the_case_sources() -> None:
    manifest = _manifest(_doc("doc1"), _doc("doc2", path="docs/doc2.md"))
    qrel = _qrel(document_key="doc2")
    with pytest.raises(ValueError, match="qrel source or version is outside case"):
        validate_labels([_case()], manifest, [qrel])


def test_split_by_group_assigns_every_split() -> None:
    # Different cases must not share a source group or a conversation group.
    tuning = _case(case_id="t", split="tuning", source_documents=["doc1"])
    holdout = _case(
        case_id="h", split="holdout", conversation_group="s2", source_documents=["doc2"]
    )
    smoke = _case(case_id="s", split="smoke", conversation_group="s3", source_documents=["doc3"])
    manifest = _manifest(
        _doc("doc1", group="g1"),
        _doc("doc2", group="g2", path="docs/doc2.md"),
        _doc("doc3", group="g3", path="docs/doc3.md"),
    )
    output = split_by_group([tuning, holdout, smoke], manifest)
    assert [c.case_id for c in output["tuning"]] == ["t"]
    assert [c.case_id for c in output["holdout"]] == ["h"]
    assert [c.case_id for c in output["smoke"]] == ["s"]


def test_split_by_group_rejects_a_source_group_leak() -> None:
    first = _case(case_id="t", split="tuning")
    second = _case(case_id="h", split="holdout", conversation_group="s2")
    with pytest.raises(ValueError, match="split leakage: source"):
        split_by_group([first, second], _manifest())


def test_split_by_group_rejects_a_session_leak() -> None:
    # Same conversation group, but distinct source groups so only the session
    # key can be responsible for the leak.
    first = _case(case_id="t", split="tuning", source_documents=["doc1"])
    second = _case(case_id="h", split="holdout", source_documents=["doc2"])
    manifest = _manifest(
        _doc("doc1", group="g1"),
        _doc("doc2", group="g2", path="docs/doc2.md"),
    )
    with pytest.raises(ValueError, match="split leakage: session"):
        split_by_group([first, second], manifest)


def test_split_by_group_rejects_unknown_sources() -> None:
    case = _case(source_documents=["ghost"])
    with pytest.raises(ValueError, match="unknown source document"):
        split_by_group([case], _manifest())


def test_validate_rejects_duplicate_qrel_evidence_identity() -> None:
    with pytest.raises(ValueError, match="duplicate qrel evidence identity"):
        validate_labels([_case()], _manifest(), [_qrel(), _qrel()])
