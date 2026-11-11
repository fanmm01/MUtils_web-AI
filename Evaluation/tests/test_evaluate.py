from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from Evaluation.dataset import Case, Qrel
from Evaluation.evaluate import Config, RecordedAdapter, _observe, evaluate
from Evaluation.report import write_report

from qa_contracts.answers import (
    Answer,
    AnswerTerminal,
    Citation,
    CitationDetail,
    Hit,
    RetrievalConfig,
    RetrievalReceipt,
    SearchResult,
)
from qa_contracts.evaluation import EvaluationReport, FailureCategory
from qa_contracts.knowledge import Locator, LocatorKind, Snapshot
from qa_contracts.models import (
    ExecutionLocation,
    InferenceBinding,
    InferencePolicy,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_contracts.selection import (
    PinnedKBTarget,
    ResolvedScope,
    SelectionResult,
    SelectionStatus,
)


class FakeAdapter:
    def __init__(self, search: SearchResult, answer: Answer, detail: CitationDetail) -> None:
        self.search_result = search
        self.answer_result = answer
        self.detail = detail

    def search(self, case: Case, config: Config) -> tuple[SearchResult, float]:
        return self.search_result, 2.0

    def answer(self, case: Case, config: Config) -> tuple[Answer, float]:
        return self.answer_result, 8.0

    def citation(self, answer_id: str, citation_id: str) -> CitationDetail:
        return self.detail

    def snapshot(self, version_id: str) -> Snapshot:
        raise AssertionError("not used by _observe")


def _case() -> Case:
    return Case.model_validate(
        {
            "case_id": "c1",
            "question": "如何安装？",
            "answerable": True,
            "required_kbs": ["kb1"],
            "candidate_kbs": ["kb1", "kb2"],
            "conversation_group": "s1",
            "source_documents": ["doc1"],
            "split": "smoke",
            "language": "zh",
            "difficulty": "normal",
            "expected_selection": "resolved",
        }
    )


def _config(tmp_path: Path) -> Config:
    # The dataset files are written by ``_write_dataset``; do not clobber them.
    for name in ("manifest.json", "cases.jsonl", "qrels.json"):
        (tmp_path / name).touch(exist_ok=True)
    return Config(
        manifest=tmp_path / "manifest.json",
        cases=tmp_path / "cases.jsonl",
        qrels=tmp_path / "qrels.json",
        split="smoke",
        published_versions={"kb1": "ver1", "kb2": "ver2"},
        mode="keyword",
        selection_mode="auto",
        outdir=tmp_path / "out",
        report_id="r1",
        recording=tmp_path / "recording.json",
    )


def _adapter(
    *,
    bad_detail: bool = False,
    wrong_hit_version: bool = False,
    citation_chunk: str = "chunk1",
) -> FakeAdapter:
    locator = Locator(kind=LocatorKind.MARKDOWN_LINES, start_line=1, end_line=2)
    target = PinnedKBTarget(kb_id="kb1", version_id="ver1")
    scope = ResolvedScope(scope_id="scope1", targets=[target])
    hit = Hit(
        kb_id="kb1",
        version_id="wrong" if wrong_hit_version else "ver1",
        revision_id="rev1",
        chunk_id="chunk1",
        content_hash="hash1",
        text="依据",
        score=1.0,
        locator=locator,
    )
    search = SearchResult(
        selection_result=SelectionResult(
            status=SelectionStatus.RESOLVED, mode="auto", targets=[target]
        ),
        resolved_scope=scope,
        hits=[hit],
    )
    digest = "sha256:" + "a" * 64
    identity = ModelIdentity(
        model_id="model1",
        exact_tag="model:1",
        digest=digest,
        identity_status="resolved",
        runtime_target_id="ollama1",
    )
    roles = [
        RoleBinding(
            role=role,
            policy=InferencePolicy.LOCAL_ONLY,
            identity=identity,
            location=ExecutionLocation.LOCAL,
            runtime_target_id="ollama1",
        )
        for role in (ModelRole.GENERATOR, ModelRole.SUPPORT_CHECKER)
    ]
    binding = InferenceBinding(
        binding_id="binding1",
        profile_revision="profile-rev1",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=roles,
    )
    citation = Citation(
        citation_id="cite1",
        chunk_id=citation_chunk,
        kb_id="kb1",
        version_id="ver1",
        revision_id="rev1",
        revision_digest=digest,
        quote="依据",
        locator=locator,
        content_hash="hash1",
        detail_path="/v1/answers/a1/citations/cite1",
    )
    answer = Answer(
        answer_id="a1",
        session_id="s1",
        question="如何安装？",
        status=AnswerTerminal.COMPLETED,
        text="根据资料安装。",
        resolved_scope=scope,
        binding=binding,
        citations=[citation],
        completed_at=datetime.now(UTC),
    )
    detail = CitationDetail(citation=citation, kb_name="KB", document_title="manual")
    if bad_detail:
        detail = detail.model_copy(
            update={"citation": citation.model_copy(update={"content_hash": "other"})}
        )
    return FakeAdapter(search, answer, detail)


def _fixture(name: str) -> Path:
    return Path(__file__).resolve().parents[1] / "fixtures" / name


def test_shipped_smoke_fixture_runs_end_to_end(tmp_path: Path) -> None:
    config = Config.model_validate_json(
        _fixture("config.example.json").read_text(encoding="utf-8")
    ).model_copy(
        update={
            "manifest": _fixture("manifest.example.json"),
            "cases": _fixture("cases.example.jsonl"),
            "qrels": _fixture("qrels.example.json"),
            "recording": _fixture("recording.example.json"),
            "outdir": tmp_path / "out",
        }
    )
    report, extras = evaluate(config, RecordedAdapter(config.recording), live=False)
    assert report.dataset.case_count == 2
    assert report.summary.answered_cases == 1
    assert report.summary.unanswerable_cases == 1
    assert report.summary.refusal_accuracy == 1.0
    assert all(case.failure_category == FailureCategory.NONE for case in report.cases)
    assert extras["evaluation_source"] == "recorded_fixture_not_quality_evidence"
    # The fixture proves protocol wiring only; it must never claim thresholds.
    assert extras["threshold_status"].startswith("not accepted")


def _recorded_receipt(receipt_id: str, top_k: int = 10) -> RetrievalReceipt:
    config = RetrievalConfig(keyword_profile="bm25", top_k=top_k, probe_budget=0)
    return RetrievalReceipt(
        receipt_id=receipt_id, effective_mode="keyword", config=config,
        config_hash=config.fingerprint(),
    )


class ReceiptedRecording(RecordedAdapter):
    def __init__(self, path, *, answer_top_k=10):
        super().__init__(path)
        self.answer_top_k = answer_top_k

    def search(self, case, config):
        search, elapsed = super().search(case, config)
        return search.model_copy(update={
            "retrieval_receipt": _recorded_receipt(f"receipt_search_{case.case_id}"),
        }), elapsed

    def answer(self, case, config):
        answer, elapsed = super().answer(case, config)
        return answer.model_copy(update={
            "retrieval_receipt": _recorded_receipt(
                f"receipt_answer_{case.case_id}", self.answer_top_k,
            ),
        }), elapsed


@pytest.mark.parametrize("mixed_config", [False, True])
def test_runner_preserves_every_search_and_answer_receipt(tmp_path: Path, mixed_config) -> None:
    config = Config.model_validate_json(
        _fixture("config.example.json").read_text(encoding="utf-8")
    ).model_copy(update={
        "manifest": _fixture("manifest.example.json"),
        "cases": _fixture("cases.example.jsonl"),
        "qrels": _fixture("qrels.example.json"),
        "recording": _fixture("recording.example.json"),
        "outdir": tmp_path / "out",
        "report_id": "receipts",
    })
    adapter = ReceiptedRecording(config.recording, answer_top_k=5 if mixed_config else 10)
    if mixed_config:
        with pytest.raises(ValueError, match="identical retrieval configs and modes"):
            evaluate(config, adapter, live=False)
        return
    report, extras = evaluate(config, adapter, live=False)
    provenance = extras["run_provenance"]
    expected = sorted(
        f"receipt_{request}_{case.case_id}"
        for case in report.cases for request in ("search", "answer")
    )
    assert provenance["receipt_ids"] == expected
    assert len(expected) == 4
    assert provenance["retrieval_receipt_id"] is None
    assert provenance["mode_verification"] == "server_reported"


def test_observe_retains_a_search_receipt_before_an_early_rejection(tmp_path: Path) -> None:
    adapter = _adapter(wrong_hit_version=True)
    receipt = _recorded_receipt("receipt_invalid_scope")
    adapter.search_result = adapter.search_result.model_copy(update={"retrieval_receipt": receipt})
    observed = []
    result = _observe(_case(), _config(tmp_path), adapter, [], receipt_sink=observed)
    assert result.failure == FailureCategory.AUTHORIZATION
    assert observed == [receipt]


def test_recorded_adapter_rejects_wrong_version_identity(tmp_path: Path) -> None:
    case = _case()
    config = _config(tmp_path)
    qrel = Qrel(
        case_id="c1",
        kb_id="kb1",
        version_id="ver1",
        revision_id="rev1",
        chunk_id="chunk1",
        locator={"kind": "markdown_lines", "start_line": 1, "end_line": 2},
        document_key="doc1",
    )
    wrong = _observe(case, config, _adapter(wrong_hit_version=True), [qrel])
    assert wrong.failure == FailureCategory.AUTHORIZATION
    invalid = _observe(case, config, _adapter(bad_detail=True), [qrel])
    assert invalid.failure == FailureCategory.CITATION
    passed = _observe(case, config, _adapter(), [qrel])
    assert passed.failure == FailureCategory.NONE
    assert passed.model_digests == ("sha256:" + "a" * 64,)


def _write_dataset(tmp_path: Path) -> None:
    manifest = {
        "corpus_id": "recorded-smoke",
        "license_approved": True,
        "documents": [
            {
                "document_key": "doc1",
                "kb_id": "kb1",
                "path": "docs/manual.md",
                "sha256": "a" * 64,
                "format": "md",
                "version_id": "ver1",
                "license": "authorized recorded fixture",
                "group": "source-group-1",
            }
        ],
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    cases = [_case().model_copy(update={"candidate_kbs": ["kb1"]}).model_dump(mode="json")]
    (tmp_path / "cases.jsonl").write_text(
        "\n".join(json.dumps(case, ensure_ascii=False) for case in cases) + "\n",
        encoding="utf-8",
    )
    qrels = [
        {
            "case_id": "c1",
            "kb_id": "kb1",
            "version_id": "ver1",
            "revision_id": "rev1",
            "chunk_id": "chunk1",
            "locator": {"kind": "markdown_lines", "start_line": 1, "end_line": 2},
            "document_key": "doc1",
        }
    ]
    (tmp_path / "qrels.json").write_text(json.dumps(qrels), encoding="utf-8")


def _snapshot() -> Snapshot:
    return Snapshot(
        version_id="ver1",
        kb_id="kb1",
        state="published",
        keyword_profile="bm25",
        keyword_index_ref="ref1",
        document_revisions={"doc1": "rev1"},
    )


def _recording(tmp_path: Path, adapter: FakeAdapter) -> Path:
    case_row = adapter.search_result.model_dump(mode="json")
    answer_row = adapter.answer_result.model_dump(mode="json")
    detail = adapter.detail.model_dump(mode="json")
    payload = {
        "snapshots": {"ver1": _snapshot().model_dump(mode="json")},
        "cases": {
            "c1": {
                "search": case_row,
                "answer": answer_row,
                "search_ms": 2.0,
                "answer_ms": 8.0,
                "citations": {"cite1": detail},
            }
        },
    }
    path = tmp_path / "recording.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_full_recorded_run_emits_valid_report(tmp_path: Path) -> None:
    _write_dataset(tmp_path)
    path = _recording(tmp_path, _adapter())
    config = _config(tmp_path).model_copy(
        update={"recording": path, "published_versions": {"kb1": "ver1"}}
    )
    report, extras = evaluate(config, RecordedAdapter(path), live=False)
    EvaluationReport.model_validate(report.model_dump(mode="json"))
    assert report.environment.live is False
    assert report.dataset.licensed is True
    assert report.summary.answered_cases == 1
    assert report.summary.positive_recall[0].value == 1.0
    assert report.cases[0].failure_category == FailureCategory.NONE
    assert extras["evaluation_source"] == "recorded_fixture_not_quality_evidence"
    json_path, md_path = write_report(report, extras, config.outdir)
    assert json.loads(json_path.read_text(encoding="utf-8"))["report_id"] == "r1"
    assert "## Strata" in md_path.read_text(encoding="utf-8")
    assert extras["threshold_status"].startswith("not accepted")
    assert extras["strata"]["language:zh"]["recall_at_10"] == 1.0


def test_recorded_run_marks_live_flag_and_adapter_mismatch(tmp_path: Path) -> None:
    _write_dataset(tmp_path)
    path = _recording(tmp_path, _adapter())
    config = _config(tmp_path).model_copy(update={"recording": path})
    with pytest.raises(ValueError, match="HTTP adapter"):
        evaluate(config, RecordedAdapter(path), live=True)


def test_recorded_run_rejects_vector_snapshot_and_missing_published_identity(
    tmp_path: Path,
) -> None:
    _write_dataset(tmp_path)
    adapter = _adapter()
    path = _recording(tmp_path, adapter)
    data = json.loads(path.read_text(encoding="utf-8"))
    draft = dict(data["snapshots"]["ver1"])
    draft["state"] = "draft"
    data["snapshots"]["ver1"] = draft
    path.write_text(json.dumps(data), encoding="utf-8")
    # The manifest/qrels still label ``ver1``; a draft is rejected as not published.
    # The runner rejects the pinned set that the fixture manifest does not label
    # before it ever reads the recording, so pin only the labeled version here.
    config = _config(tmp_path).model_copy(
        update={"recording": path, "published_versions": {"kb1": "ver1"}}
    )
    with pytest.raises(ValueError, match="published snapshot identity"):
        evaluate(config, RecordedAdapter(path), live=False)

    vector = dict(_snapshot().model_dump(mode="json"))
    vector["vector_index"] = "present"
    vector["vector_index_ref"] = "ref2"
    vector["embedding_fingerprint"] = {
        "profile_key": "emb",
        "model_id": "embed",
        "dimension": 4,
        "identity": {
            "model_id": "embed",
            "exact_tag": "embed:1",
            "digest": "sha256:" + "b" * 64,
            "identity_status": "resolved",
        },
        "digest": "sha256:" + "b" * 64,
    }
    data = json.loads(path.read_text(encoding="utf-8"))
    data["snapshots"]["ver1"] = vector
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="vector-backed snapshot"):
        evaluate(config, RecordedAdapter(path), live=False)


def test_pinned_version_must_match_the_labeled_manifest_version(tmp_path: Path) -> None:
    """A pinned version outside the manifest/qrels must be rejected, not scored."""
    _write_dataset(tmp_path)
    path = _recording(tmp_path, _adapter())
    data = json.loads(path.read_text(encoding="utf-8"))
    other = dict(data["snapshots"]["ver1"])
    other["version_id"] = "ver_OTHER_RELEASE"
    data["snapshots"]["ver_OTHER_RELEASE"] = other
    path.write_text(json.dumps(data), encoding="utf-8")
    config = _config(tmp_path).model_copy(
        update={"recording": path, "published_versions": {"kb1": "ver_OTHER_RELEASE"}}
    )
    with pytest.raises(ValueError, match="not the version labeled in the manifest"):
        evaluate(config, RecordedAdapter(path), live=False)


def test_citation_outside_qrels_is_invalid(tmp_path: Path) -> None:
    """An unlabeled chunk must not count as mechanically valid evidence."""
    case = _case()
    config = _config(tmp_path)
    qrel = Qrel(
        case_id="c1",
        kb_id="kb1",
        version_id="ver1",
        revision_id="rev1",
        chunk_id="chunk1",
        locator={"kind": "markdown_lines", "start_line": 1, "end_line": 2},
        document_key="doc1",
    )
    adapter = _adapter(citation_chunk="chunk_OUTSIDE_QRELS")
    result = _observe(case, config, adapter, [qrel])
    assert result.citation_valid == (False,)
    assert result.failure == FailureCategory.CITATION


def test_recorded_run_preserves_case_and_evidence_identity(tmp_path: Path) -> None:
    case = _case()
    config = _config(tmp_path)
    qrel = Qrel(
        case_id="c1",
        kb_id="kb1",
        version_id="ver1",
        revision_id="rev1",
        chunk_id="chunk1",
        locator={"kind": "markdown_lines", "start_line": 1, "end_line": 2},
        document_key="doc1",
    )
    result = _observe(case, config, _adapter(), [qrel])
    assert result.case.case_id == "c1"
    assert result.retrieved[0].version_id == "ver1"
    assert result.citation_ids == ("cite1",)
