"""Branches in the provenance model, review parser and report guards."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from Evaluation.dataset import Case, Qrel
from Evaluation.provenance import RunProvenance, build_provenance, new_run_id
from Evaluation.report import (
    Observation,
    _report_digest,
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
    RetrievedEvidence,
)

MANIFEST = "sha256:" + "a" * 64
CASES = "sha256:" + "b" * 64
QRELS = "sha256:" + "c" * 64


def test_run_id_is_unique_and_prefixed() -> None:
    first, second = new_run_id(), new_run_id()
    assert first.startswith("run_") and first != second


def test_build_provenance_marks_missing_config_unverified() -> None:
    provenance = build_provenance(
        run_id="run_a",
        source="live_http",
        service_build={"health": None},
        retrieval_config=None,
        pinned_versions={"kb1": "v1"},
        manifest_hash=MANIFEST,
        cases_hash=CASES,
        qrels_hash=QRELS,
        started_at="2026-11-09T00:00:00Z",
    )
    # Gate ruling: a config dict is caller-supplied and proves nothing. Only a
    # server-issued receipt can mark a run server_reported.
    assert provenance.mode_verification == "unverified"
    assert provenance.retrieval_config_hash is None
    assert provenance.retrieval_mode is None
    assert provenance.retrieval_receipt_id is None
    assert "no server-issued retrieval receipt" in provenance.mode_verification_note


def test_build_provenance_trusts_a_real_receipt() -> None:
    from qa_contracts.answers import RetrievalConfig, RetrievalReceipt

    config = RetrievalConfig(
        keyword_profile="zh-bm25-v1",
        embedding_fingerprints=["fp-1"],
        top_k=10,
        probe_budget=0,
    )
    receipt = RetrievalReceipt(
        receipt_id="receipt_1",
        effective_mode="fusion",
        config=config,
        config_hash=config.fingerprint(),
    )
    provenance = build_provenance(
        run_id="run_a",
        source="live_http",
        service_build={},
        retrieval_config=None,
        pinned_versions={"kb1": "v1"},
        manifest_hash=MANIFEST,
        cases_hash=CASES,
        qrels_hash=None,
        started_at="2026-11-09T00:00:00Z",
        finished_at="2026-11-09T00:00:01Z",
        receipts=[receipt],
    )
    assert provenance.mode_verification == "server_reported"
    assert provenance.retrieval_mode == "fusion"
    assert provenance.retrieval_receipt_id == "receipt_1"
    assert provenance.retrieval_config_hash == config.fingerprint()
    assert provenance.finished_at


def test_build_provenance_rejects_inconsistent_receipts() -> None:
    from qa_contracts.answers import RetrievalConfig, RetrievalReceipt

    config = RetrievalConfig(
        keyword_profile="zh-bm25-v1",
        embedding_fingerprints=["fp"],
        top_k=5,
        probe_budget=0,
    )
    base = RetrievalReceipt(
        receipt_id="receipt_1",
        effective_mode="fusion",
        config=config,
        config_hash=config.fingerprint(),
    )
    tampered = base.model_copy(update={"config_hash": "sha256:" + "0" * 64})
    kwargs = dict(
        run_id="run_a",
        source="live_http",
        service_build={},
        retrieval_config=None,
        pinned_versions={"kb1": "v1"},
        manifest_hash=MANIFEST,
        cases_hash=CASES,
        qrels_hash=None,
        started_at="2026-11-09T00:00:00Z",
    )
    with pytest.raises(ValueError, match="config_hash"):
        build_provenance(**kwargs, receipts=[tampered])
    second = base.model_copy(update={"receipt_id": "receipt_2"})
    combined = build_provenance(**kwargs, receipts=[second, base, second])
    assert combined.receipt_ids == ["receipt_1", "receipt_2"]
    assert combined.retrieval_receipt_id is None
    assert combined.retrieval_config_hash == config.fingerprint()
    assert combined.mode_verification == "server_reported"
    same_orderless = build_provenance(**kwargs, receipts=[base, second])
    assert combined.fingerprint() == same_orderless.fingerprint()
    replaced = base.model_copy(update={"receipt_id": "receipt_3"})
    assert combined.fingerprint() != build_provenance(
        **kwargs, receipts=[base, replaced],
    ).fingerprint()
    single = build_provenance(**kwargs, receipts=[base])
    legacy = RunProvenance.model_validate(single.model_dump(exclude={"receipt_ids"}))
    assert single.fingerprint() == legacy.fingerprint()
    assert legacy.observed_receipt_ids() == ["receipt_1"]

    changed = config.model_copy(update={"top_k": 10})
    different_config = second.model_copy(update={
        "config": changed, "config_hash": changed.fingerprint(),
    })
    with pytest.raises(ValueError, match="identical retrieval configs and modes"):
        build_provenance(**kwargs, receipts=[base, different_config])
    different_mode = second.model_copy(update={"effective_mode": "vector"})
    with pytest.raises(ValueError, match="identical retrieval configs and modes"):
        build_provenance(**kwargs, receipts=[base, different_mode])
    # Reusing an id with another valid configuration cannot hide inconsistency.
    with pytest.raises(ValueError, match="identical retrieval configs and modes"):
        build_provenance(**kwargs, receipts=[
            base, different_config.model_copy(update={"receipt_id": base.receipt_id}),
        ])


def test_build_provenance_rejects_an_unknown_mode_name() -> None:
    provenance = build_provenance(
        run_id="run_a",
        source="live_http",
        service_build={},
        retrieval_config={"mode": "made-up"},
        pinned_versions={"kb1": "v1"},
        manifest_hash=MANIFEST,
        cases_hash=CASES,
        qrels_hash=None,
        started_at="2026-11-09T00:00:00Z",
    )
    assert provenance.mode_verification == "unverified"


def test_fingerprint_ignores_results_but_covers_origin() -> None:
    base = dict(
        run_id="run_a",
        source="live_http",
        service_build={"health": {"status": "ok"}},
        retrieval_config=None,
        pinned_versions={"kb1": "v1"},
        manifest_hash=MANIFEST,
        cases_hash=CASES,
        qrels_hash=QRELS,
        started_at="2026-11-09T00:00:00Z",
    )
    first = build_provenance(**base)
    same_origin = build_provenance(**{**base, "run_id": "run_b"})
    other_source = build_provenance(**{**base, "source": "recorded_fixture"})
    assert first.fingerprint() == same_origin.fingerprint()
    assert first.fingerprint() != other_source.fingerprint()
    assert RunProvenance.model_validate(first.model_dump(mode="json")) == first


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


def _review_payload(**entry: object) -> dict[str, object]:
    values: dict[str, object] = {
        "sentences": 1,
        "supported": 1,
        "answer_digest": None,
        "citations": [],
        "model_digests": [],
        "profile_revision": None,
    }
    values.update(entry)
    return {
        "reviewed_by": "r",
        "review_type": "owner_self_check",
        "dataset": {"manifest_hash": MANIFEST, "cases_hash": CASES, "qrels_hash": QRELS},
        "cases": {"c1": values},
    }


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"review_type": "guess"}, "review_type"),
        (
            {"dataset": {"manifest_hash": "nope", "cases_hash": CASES, "qrels_hash": QRELS}},
            "immutable dataset hashes",
        ),
        ({"cases": []}, "cases mapping"),
        ({"cases": {"": {"sentences": 1, "supported": 1}}}, "case_id must be nonempty"),
        ({"cases": {"c1": {"sentences": 1.5, "supported": 1}}}, "must be integers"),
        (
            {"cases": {"c1": {"sentences": 1, "supported": 1, "answer_digest": 7}}},
            "invalid answer digest",
        ),
        (
            {"cases": {"c1": {"sentences": 1, "supported": 1, "citations": "x"}}},
            "citation and model identities",
        ),
        (
            {
                "cases": {
                    "c1": {
                        "sentences": 1,
                        "supported": 1,
                        "citations": [["a", "b", "c", ""]],
                        "model_digests": [],
                    }
                }
            },
            "invalid citation identity",
        ),
        (
            {
                "cases": {
                    "c1": {
                        "sentences": 1,
                        "supported": 1,
                        "model_digests": ["not-a-digest"],
                        "citations": [],
                    }
                }
            },
            "invalid model identity",
        ),
        (
            {
                "cases": {
                    "c1": {
                        "sentences": 1,
                        "supported": 1,
                        "profile_revision": 3,
                        "citations": [],
                        "model_digests": [],
                    }
                }
            },
            "invalid profile revision",
        ),
    ],
)
def test_load_support_review_rejects_malformed_entries(
    tmp_path: Path, change: dict[str, object], message: str
) -> None:
    path = tmp_path / "review.json"
    path.write_text(json.dumps({**_review_payload(), **change}), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_support_review(path)


def test_apply_support_review_rejects_legacy_and_wrong_dataset() -> None:
    observation = Observation(
        case=_case(), predicted_kbs=["kb1"], selection_status="resolved", retrieved=[]
    )
    with pytest.raises(ValueError, match="legacy case-id-only"):
        apply_support_review(
            [observation],
            {"cases": {"c1": {"sentences": 1, "supported": 1}}},
            dataset_manifest_hash=MANIFEST,
            dataset_cases_hash=CASES,
            dataset_qrels_hash=QRELS,
        )
    with pytest.raises(ValueError, match="dataset identity differs"):
        apply_support_review(
            [observation],
            _review_payload(),
            dataset_manifest_hash=MANIFEST,
            dataset_cases_hash="sha256:" + "d" * 64,
            dataset_qrels_hash=QRELS,
        )


def test_apply_support_review_records_the_review_type() -> None:
    observation = Observation(
        case=_case(), predicted_kbs=["kb1"], selection_status="resolved", retrieved=[]
    )
    reviewed = apply_support_review(
        [observation],
        _review_payload(sentences=3, supported=2),
        dataset_manifest_hash=MANIFEST,
        dataset_cases_hash=CASES,
        dataset_qrels_hash=QRELS,
    )
    assert reviewed[0].human_review_type == "owner_self_check"
    assert reviewed[0].human_reviewed_citations == 3


def _report(mode: str, *, chunk: str, refusals: int = 0, qrel_chunk: str | None = None):
    observations = [
        Observation(
            case=_case().model_copy(update={"case_id": f"c{index}"}),
            predicted_kbs=["kb1"],
            selection_status="resolved",
            retrieved=[
                RetrievedEvidence(kb_id="kb1", version_id="v1", revision_id="r1", chunk_id=chunk)
            ],
            refused=index < refusals,
        )
        for index in range(2)
    ]
    report, extras = build_report(
        f"rep-{mode}",
        EvaluationDataset(
            manifest_hash=MANIFEST,
            cases_hash=CASES,
            qrels_hash=QRELS,
            split="smoke",
            licensed=True,
            case_count=2,
        ),
        EvaluationScope(published_versions={"kb1": "v1"}, mode=mode),
        EvaluationEnvironment(os="test", python="3.12"),
        observations,
        [],
        [
            _qrel().model_copy(update={"case_id": f"c{index}", "chunk_id": qrel_chunk or "chunk1"})
            for index in range(2)
        ],
    )
    return report, extras


def test_compare_rejects_missing_sidecar_and_bad_mode_pairs() -> None:
    first, _ = _report("keyword", chunk="chunk_a")
    second, _ = _report("fusion", chunk="chunk_b")
    with pytest.raises(ValueError, match="provenance sidecar"):
        compare_ablations([first, second])
    with pytest.raises(ValueError, match="distinct retrieval mode"):
        compare_ablations([first, first])
    with pytest.raises(ValueError, match="at least two"):
        compare_ablations([first])
    with pytest.raises(ValueError, match="exactly one provenance"):
        compare_ablations([first, second], provenances=[])


def _bound(report, **overrides):
    """A provenance record bound to this exact report (digest included)."""
    base = dict(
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
    base.update(overrides)
    return build_provenance(**base).model_copy(update={"report_digest": _report_digest(report)})


def test_compare_rejects_mismatched_provenance_fields() -> None:
    first, _ = _report("keyword", chunk="chunk_a")
    second, _ = _report("fusion", chunk="chunk_b")
    good = _bound(first, run_id="run_a")
    wrong_versions = _bound(second, run_id="run_b", pinned_versions={"kb1": "v2"})
    with pytest.raises(ValueError, match="published versions"):
        compare_ablations([first, second], provenances=[good, wrong_versions])
    wrong_source = _bound(second, run_id="run_b", source="live_http")
    with pytest.raises(ValueError, match="source does not match"):
        compare_ablations([first, second], provenances=[good, wrong_source])


def test_zero_gain_is_not_reported_when_metrics_differ() -> None:
    # Only one arm matches its qrels, so recall differs between the arms.
    first, _ = _report("keyword", chunk="chunk_a", qrel_chunk="chunk_a")
    second, _ = _report("fusion", chunk="chunk_b", qrel_chunk="chunk_other")
    provenances = [_bound(first, run_id="run_a"), _bound(second, run_id="run_b")]
    result = compare_ablations([first, second], provenances=provenances)
    assert result["zero_gain_observation"] is None


def test_write_report_rejects_invalid_provenance_and_reports_immutability(tmp_path: Path) -> None:
    report, extras = _report("keyword", chunk="chunk_a")
    with pytest.raises(ValueError, match="published versions"):
        write_report(
            report,
            {
                "run_provenance": build_provenance(
                    run_id="run_a",
                    source="recorded_fixture",
                    service_build={},
                    retrieval_config=None,
                    pinned_versions={"kb1": "v9"},
                    manifest_hash=MANIFEST,
                    cases_hash=CASES,
                    qrels_hash=QRELS,
                    started_at="2026-11-09T00:00:00Z",
                ).model_dump(mode="json")
            },
            tmp_path,
        )
    with pytest.raises(ValueError, match="dataset hashes"):
        write_report(
            report,
            {
                "run_provenance": build_provenance(
                    run_id="run_a",
                    source="recorded_fixture",
                    service_build={},
                    retrieval_config=None,
                    pinned_versions={"kb1": "v1"},
                    manifest_hash=MANIFEST,
                    cases_hash="sha256:" + "e" * 64,
                    qrels_hash=QRELS,
                    started_at="2026-11-09T00:00:00Z",
                ).model_dump(mode="json")
            },
            tmp_path,
        )
    assert not (tmp_path / "report.json").exists()
    write_report(report, extras, tmp_path)
    with pytest.raises(FileExistsError, match="immutable"):
        write_report(report, extras, tmp_path)


def test_write_report_rejects_a_copyable_quote(tmp_path: Path) -> None:
    report, extras = _report("keyword", chunk="chunk_a")
    payload = report.model_copy(
        update={
            "cases": [
                report.cases[0].model_copy(
                    update={
                        "retrieved": [
                            report.cases[0]
                            .retrieved[0]
                            .model_copy(update={"quote": "copied passage"})
                        ]
                    }
                )
            ]
        }
    )
    with pytest.raises(ValueError, match="copied source excerpts"):
        write_report(payload, extras, tmp_path)


def test_write_report_rejects_model_identity_violations(tmp_path: Path) -> None:
    report, extras = _report("keyword", chunk="chunk_a")
    live = report.model_copy(
        update={"environment": report.environment.model_copy(update={"live": True})}
    )
    unlicensed = live.model_copy(
        update={"dataset": live.dataset.model_copy(update={"licensed": False})}
    )
    with pytest.raises(ValueError, match="approved corpus"):
        write_report(unlicensed, extras, tmp_path / "a")
    with pytest.raises(ValueError, match="verified immutable model identities"):
        write_report(live, {"model_identity_status": "unknown"}, tmp_path / "b")
    with pytest.raises(ValueError, match="must pin its model digests"):
        write_report(live, {"model_identity_status": "resolved"}, tmp_path / "c")
    pinned = live.model_copy(
        update={"scope": live.scope.model_copy(update={"model_digests": ["sha256:" + "f" * 64]})}
    )
    with pytest.raises(ValueError, match="cannot pin model digests"):
        write_report(pinned, {"model_identity_status": "not_invoked"}, tmp_path / "d")
