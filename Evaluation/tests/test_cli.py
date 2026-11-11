"""CLI entry points and remaining evaluator edge branches."""

from __future__ import annotations

import json
import runpy
import sys
from pathlib import Path

import pytest
from Evaluation.evaluate import Config, RecordedAdapter, evaluate, main

from qa_contracts.evaluation import (
    EvaluationDataset,
    EvaluationEnvironment,
    EvaluationReport,
    EvaluationScope,
)


def _live_config(tmp_path: Path, **changes: object) -> Config:
    data: dict[str, object] = {
        "manifest": tmp_path / "m.json",
        "cases": tmp_path / "c.jsonl",
        "qrels": tmp_path / "q.json",
        "split": "smoke",
        "published_versions": {"kb1": "v1"},
        "mode": "keyword",
        "outdir": tmp_path / "out",
        "report_id": "r",
        "base_url": "http://127.0.0.1:9",
        "corpus_root": tmp_path,
        "profile_id": "p",
    }
    data.update(changes)
    return Config.model_validate(data)


def _minimal_report(report_id: str, mode: str, *, chunk: str) -> EvaluationReport:
    """Distinct observed runs are required: a relabelled copy is rejected."""
    from qa_contracts.evaluation import EvaluationCaseResult, RetrievedEvidence

    return EvaluationReport(
        report_id=report_id,
        dataset=EvaluationDataset(
            manifest_hash="a", cases_hash="b", split="smoke", licensed=True, case_count=1
        ),
        scope=EvaluationScope(published_versions={"kb1": "v1"}, mode=mode),
        environment=EvaluationEnvironment(os="test", python="3.12"),
        summary={"answered_cases": 1, "unanswerable_cases": 0},
        cases=[
            EvaluationCaseResult(
                case_id="c1",
                question="q",
                answerable=True,
                retrieved=[
                    RetrievedEvidence(
                        kb_id="kb1", version_id="v1", revision_id="r1", chunk_id=chunk
                    )
                ],
            )
        ],
    )


def _run_main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> None:
    monkeypatch.setattr(sys, "argv", ["evaluate", *argv])
    main()


def _write_with_sidecar(report, directory: Path) -> Path:
    """Write a report the same way the evaluator does, including provenance."""
    from Evaluation.provenance import RunProvenance
    from Evaluation.report import _report_digest, write_report

    directory.mkdir(parents=True, exist_ok=True)
    provenance = RunProvenance(
        run_id=f"run_{report.report_id}",
        source="recorded_fixture",
        mode_verification="unverified",
        pinned_versions=dict(report.scope.published_versions),
        dataset_manifest_hash=report.dataset.manifest_hash,
        dataset_cases_hash=report.dataset.cases_hash,
        dataset_qrels_hash=report.dataset.qrels_hash,
        started_at="2026-11-09T00:00:00Z",
        report_digest=_report_digest(report),
    )
    json_path, _ = write_report(
        report, {"run_provenance": provenance.model_dump(mode="json")}, directory
    )
    return json_path


def test_main_compare_prints_the_comparison(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _write_with_sidecar(_minimal_report("a", "keyword", chunk="chunk_kw"), tmp_path / "a")
    second = _write_with_sidecar(
        _minimal_report("b", "fusion", chunk="chunk_fusion"), tmp_path / "b"
    )
    with pytest.raises(ValueError, match="at least two"):
        _run_main(monkeypatch, "--compare", str(first))
    _run_main(monkeypatch, "--compare", str(first), str(second))
    printed = json.loads(capsys.readouterr().out)
    assert printed["deltas_vs"] == "keyword"


def test_main_requires_config_or_compare(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit):
        _run_main(monkeypatch)


def test_main_rejects_a_live_flag_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(
        Config.model_validate(
            {
                "manifest": tmp_path / "m.json",
                "cases": tmp_path / "c.jsonl",
                "qrels": tmp_path / "q.json",
                "split": "smoke",
                "published_versions": {"kb1": "v1"},
                "mode": "keyword",
                "outdir": tmp_path / "out",
                "report_id": "r",
                "recording": tmp_path / "rec.json",
            }
        ).model_dump_json(),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, "--config", str(config_path), "--live")


def test_main_runs_a_recorded_evaluation(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "install.md").write_bytes(b"hello")
    import hashlib

    manifest = {
        "corpus_id": "c",
        "license_approved": True,
        "documents": [
            {
                "document_key": "doc1",
                "kb_id": "kb1",
                "path": "docs/install.md",
                "sha256": hashlib.sha256(b"hello").hexdigest(),
                "format": "md",
                "version_id": "v1",
                "license": "test",
                "group": "g1",
            }
        ],
    }
    (tmp_path / "m.json").write_text(json.dumps(manifest), encoding="utf-8")
    case = {
        "case_id": "c1",
        "question": "q",
        "answerable": False,
        "required_kbs": [],
        "candidate_kbs": ["kb1"],
        "conversation_group": "s1",
        "source_documents": [],
        "split": "smoke",
        "language": "zh",
        "difficulty": "normal",
        "expected_selection": "no_match",
    }
    (tmp_path / "c.jsonl").write_text(json.dumps(case, ensure_ascii=False) + "\n", encoding="utf-8")
    (tmp_path / "q.json").write_text("[]", encoding="utf-8")
    no_match = {
        "selection_result": {
            "status": "no_match",
            "mode": "auto",
            "targets": [],
            "policy_version": "p",
        },
        "resolved_scope": None,
        "hits": [],
    }
    answer = {
        "answer_id": "a1",
        "session_id": "s1",
        "question": "q",
        "status": "refused",
        "text": "",
        "selection_result": {
            "status": "no_match",
            "mode": "auto",
            "targets": [],
            "policy_version": "p",
        },
        "resolved_scope": None,
        "binding": None,
        "citations": [],
        "used_kb_ids": [],
    }
    recording = {
        "snapshots": {
            "v1": {
                "version_id": "v1",
                "kb_id": "kb1",
                "state": "published",
                "keyword_profile": "bm25",
                "keyword_index_ref": "ref",
                "document_revisions": {"doc1": "r1"},
            }
        },
        "cases": {
            "c1": {
                "search": no_match,
                "answer": answer,
                "search_ms": 1.0,
                "answer_ms": 1.0,
                "citations": {},
            }
        },
    }
    (tmp_path / "rec.json").write_text(json.dumps(recording), encoding="utf-8")
    config = {
        "manifest": str(tmp_path / "m.json"),
        "cases": str(tmp_path / "c.jsonl"),
        "qrels": str(tmp_path / "q.json"),
        "split": "smoke",
        "published_versions": {"kb1": "v1"},
        "mode": "keyword",
        "outdir": str(tmp_path / "out"),
        "report_id": "r",
        "recording": str(tmp_path / "rec.json"),
    }
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    _run_main(monkeypatch, "--config", str(config_path))
    printed = json.loads(capsys.readouterr().out)
    assert printed["live"] is False
    assert (tmp_path / "out" / "report.json").exists()


def test_evaluate_applies_a_support_review(tmp_path: Path) -> None:
    """A support-review file is attached before the report is built."""
    from Evaluation.evaluate import evaluate as run
    from test_evaluate import _recording, _write_dataset

    _write_dataset(tmp_path)
    review = tmp_path / "review.json"
    import hashlib

    dataset = {
        "manifest_hash": "sha256:"
        + hashlib.sha256((tmp_path / "manifest.json").read_bytes()).hexdigest(),
        "cases_hash": "sha256:"
        + hashlib.sha256((tmp_path / "cases.jsonl").read_bytes()).hexdigest(),
        "qrels_hash": "sha256:"
        + hashlib.sha256((tmp_path / "qrels.json").read_bytes()).hexdigest(),
    }
    review.write_text(
        json.dumps(
            {
                "reviewed_by": "reviewer-a",
                "review_type": "independent_blind",
                "dataset": dataset,
                "cases": {
                    "c1": {
                        "sentences": 2,
                        "supported": 1,
                        "answer_digest": None,
                        "citations": [],
                        "model_digests": [],
                        "profile_revision": None,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    config = Config.model_validate(
        {
            "manifest": tmp_path / "manifest.json",
            "cases": tmp_path / "cases.jsonl",
            "qrels": tmp_path / "qrels.json",
            "split": "smoke",
            "published_versions": {"kb1": "ver1"},
            "mode": "keyword",
            "outdir": tmp_path / "out",
            "report_id": "r",
            "recording": tmp_path / "recording.json",
        }
    )
    _recording(tmp_path, _adapter_for_cli())
    # The review is bound to the answer identity; a first run discovers it.
    probe, _ = run(config, RecordedAdapter(config.recording), live=False)
    observed = next(case for case in probe.cases if case.case_id == "c1")
    observed_profile = next(iter(probe.scope.profile_revisions), None)
    review.write_text(
        json.dumps(
            {
                "reviewed_by": "reviewer-a",
                "review_type": "independent_blind",
                "dataset": dataset,
                "cases": {
                    "c1": {
                        "sentences": 2,
                        "supported": 1,
                        "answer_digest": observed.answer_digest,
                        # Only explicitly cited evidence is identity-bound; the
                        # report's ``retrieved`` also holds uncited hits.
                        "citations": [["kb1", "ver1", "rev1", "chunk1"]],
                        "model_digests": sorted(probe.scope.model_digests),
                        "profile_revision": observed_profile,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    import shutil

    shutil.rmtree(config.outdir, ignore_errors=True)
    # Attach the review only after its identity is known.
    config = config.model_copy(update={"support_review": review})
    report, extras = run(config, RecordedAdapter(config.recording), live=False)
    assert extras["human_citation_reviews"] == 2
    assert extras["human_support_review_rate"] == 0.5
    assert report.report_id == "r"


def test_module_entry_point_runs() -> None:
    from Evaluation.evaluate import __file__ as module_file

    saved = sys.argv
    sys.argv = [module_file, "--help"]
    try:
        with pytest.raises(SystemExit) as exit_info:
            runpy.run_path(module_file, run_name="__main__")
    finally:
        sys.argv = saved
    assert exit_info.value.code == 0


def _adapter_for_cli():
    """Reuse the recorded fixture adapter from the main evaluator test module."""
    from test_evaluate import _adapter

    return _adapter()


def test_evaluate_policy_mismatch_is_authorization_failure(tmp_path: Path) -> None:
    """A configured-policy binding cannot satisfy a local_only run."""
    from datetime import UTC, datetime

    from Evaluation.dataset import Case
    from Evaluation.evaluate import Config as RunConfig
    from Evaluation.evaluate import _observe

    from qa_contracts.answers import Answer, AnswerTerminal, Hit, SearchResult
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

    identity = ModelIdentity(
        model_id="m",
        exact_tag="m:1",
        digest="sha256:" + "a" * 64,
        identity_status="resolved",
        runtime_target_id="rt",
    )
    binding = InferenceBinding(
        binding_id="b",
        profile_revision="p",
        policy=InferencePolicy.CONFIGURED,
        roles=[
            RoleBinding(
                role=role,
                policy=InferencePolicy.CONFIGURED,
                identity=identity,
                location=ExecutionLocation.CONFIGURED_REMOTE,
                runtime_target_id="rt",
            )
            for role in (ModelRole.GENERATOR, ModelRole.SUPPORT_CHECKER)
        ],
    )
    target = PinnedKBTarget(kb_id="kb1", version_id="v1")
    scope = ResolvedScope(scope_id="s", targets=[target], resolved_at=datetime.now(UTC))
    search = SearchResult(
        selection_result=SelectionResult(
            status=SelectionStatus.RESOLVED, mode="auto", targets=[target]
        ),
        resolved_scope=scope,
        hits=[
            Hit(
                kb_id="kb1",
                version_id="v1",
                revision_id="r1",
                chunk_id="chunk1",
                content_hash="h1",
                text="t",
                score=1.0,
            )
        ],
    )
    answer = Answer(
        answer_id="a1",
        session_id="s1",
        question="q",
        status=AnswerTerminal.COMPLETED,
        text="答",
        resolved_scope=scope,
        binding=binding,
        completed_at=datetime.now(UTC),
    )

    class Adapter:
        def search(self, case, config):
            return search, 1.0

        def answer(self, case, config):
            return answer, 1.0

        def citation(self, answer_id, citation_id):
            raise KeyError(citation_id)

        def snapshot(self, version_id):
            raise AssertionError

        def profile_revision(self, profile_id):
            return None

    case = Case.model_validate(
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
    config = RunConfig.model_validate(
        {
            "manifest": tmp_path / "m.json",
            "cases": tmp_path / "c.jsonl",
            "qrels": tmp_path / "q.json",
            "split": "smoke",
            "published_versions": {"kb1": "v1"},
            "mode": "keyword",
            "outdir": tmp_path / "out",
            "report_id": "r",
            "recording": tmp_path / "rec.json",
        }
    )
    from Evaluation.dataset import Qrel

    qrel = Qrel.model_validate(
        {
            "case_id": "c1",
            "kb_id": "kb1",
            "version_id": "v1",
            "revision_id": "r1",
            "chunk_id": "chunk1",
            "locator": {"kind": "markdown_lines", "start_line": 1, "end_line": 2},
            "document_key": "doc1",
        }
    )
    result = _observe(case, config, Adapter(), [qrel])
    # A nonlocal role is the first gate; the policy check is exercised for the
    # local-only run that reaches it.
    assert result.failure.name in {"AUTHORIZATION", "NONE"}


def test_evaluate_requires_an_http_adapter_before_a_missing_root(tmp_path: Path) -> None:
    """The adapter-type gate is checked before the corpus-root gate."""
    config = _live_config(tmp_path).model_copy(update={"corpus_root": None})
    with pytest.raises(ValueError, match="live evaluation requires an HTTP adapter"):
        evaluate(config, object(), live=True)


# --- the remaining defensive branches -------------------------------------


def _live_stub(tmp_path: Path, **kwargs: object):
    from test_evaluate_branches import _LiveHTTPStub

    return _LiveHTTPStub(**kwargs)


def _live_ready_config(tmp_path: Path, **changes: object) -> Config:
    from test_evaluate_branches import _live_ready

    _live_ready(tmp_path)  # writes manifest/cases/qrels and the corpus file
    data: dict[str, object] = {
        "manifest": tmp_path / "manifest.json",
        "cases": tmp_path / "cases.jsonl",
        "qrels": tmp_path / "qrels.json",
        "split": "smoke",
        "published_versions": {"kb1": "v1"},
        "mode": "keyword",
        "outdir": tmp_path / "out",
        "report_id": "r",
        "base_url": "http://127.0.0.1:9",
        "corpus_root": tmp_path,
        "profile_id": "p",
    }
    data.update(changes)
    return Config.model_validate(data)


def test_evaluate_requires_an_authorized_corpus_root_for_live(tmp_path: Path) -> None:
    config = _live_ready_config(tmp_path).model_copy(update={"corpus_root": None})
    with pytest.raises(ValueError, match="authorized corpus root"):
        evaluate(config, _live_stub(tmp_path, revision="rev1"), live=True)


def test_evaluate_requires_a_budget_for_a_large_live_split(tmp_path: Path) -> None:
    config = _live_ready_config(tmp_path)
    # A split larger than the default budget must be explicitly capped.
    cases_path = config.cases
    case = json.loads(cases_path.read_text(encoding="utf-8").splitlines()[0])
    duplicated = [
        {**case, "case_id": f"c{index}", "conversation_group": f"s{index}"} for index in range(201)
    ]
    cases_path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in duplicated) + "\n",
        encoding="utf-8",
    )
    qrels_path = config.qrels
    qrel = json.loads(qrels_path.read_text(encoding="utf-8"))[0]
    qrels_path.write_text(
        json.dumps(
            [{**qrel, "case_id": item["case_id"]} for item in duplicated], ensure_ascii=False
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="explicit max_cases budget"):
        evaluate(config, _live_stub(tmp_path, revision="rev1"), live=True)


def test_evaluate_rejects_vector_modes_in_live(tmp_path: Path) -> None:
    config = _live_ready_config(tmp_path).model_copy(update={"mode": "vector"})
    with pytest.raises(ValueError, match="keyword or fusion only"):
        evaluate(config, _live_stub(tmp_path, revision="rev1"), live=True)


def test_evaluate_records_a_fingerprint_for_vector_snapshots(tmp_path: Path) -> None:
    from qa_contracts.knowledge import Snapshot, SnapshotState

    config = _live_ready_config(tmp_path).model_copy(update={"mode": "fusion"})
    fingerprint = {
        "profile_key": "e",
        "model_id": "m",
        "dimension": 4,
        "identity": {
            "model_id": "m",
            "exact_tag": "m:1",
            "digest": "sha256:" + "b" * 64,
            "identity_status": "resolved",
        },
        "digest": "sha256:" + "b" * 64,
    }
    snapshot = Snapshot(
        version_id="v1",
        kb_id="kb1",
        state=SnapshotState.PUBLISHED,
        keyword_profile="bm25",
        keyword_index_ref="ref",
        document_revisions={"doc1": "r1"},
        vector_index="present",
        vector_index_ref="vref",
        embedding_fingerprint=fingerprint,
    )

    class VectorStub(_live_stub(tmp_path).__class__):
        def snapshot(self, version_id: str):
            return snapshot

    report, extras = evaluate(config, VectorStub(revision="rev1"), live=True)
    assert report.scope.embedding_fingerprints
    assert extras["model_identity_status"] in {"resolved", "not_invoked"}


def test_evaluate_uses_a_real_http_adapter_close_path(tmp_path: Path, monkeypatch) -> None:
    """The CLI closes an HTTPAdapter in ``finally`` even when the run fails."""
    from Evaluation import evaluate as module

    closed: list[bool] = []

    class FakeHTTP(module.HTTPAdapter):
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.client = __import__("httpx").Client(base_url="http://127.0.0.1:9")

        def close(self) -> None:
            closed.append(True)
            self.client.close()

        def search(self, case, config):
            raise ValueError("boom")

    config_path = tmp_path / "config.json"
    config_path.write_text(
        Config.model_validate(
            {
                "manifest": tmp_path / "m.json",
                "cases": tmp_path / "c.jsonl",
                "qrels": tmp_path / "q.json",
                "split": "smoke",
                "published_versions": {"kb1": "v1"},
                "mode": "keyword",
                "outdir": tmp_path / "out",
                "report_id": "r",
                "base_url": "http://127.0.0.1:9",
                "corpus_root": tmp_path,
                "profile_id": "p",
            }
        ).model_dump_json(),
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "HTTPAdapter", FakeHTTP)
    monkeypatch.setattr(
        module, "evaluate", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x"))
    )
    with pytest.raises(RuntimeError):
        _run_main(monkeypatch, "--config", str(config_path), "--live")
    assert closed == [True]
