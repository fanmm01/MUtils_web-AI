"""Remaining guards: comparison identity checks and service probe branches."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from Evaluation.dataset import Case, Qrel
from Evaluation.evaluate import Config, HTTPAdapter
from Evaluation.provenance import build_provenance
from Evaluation.report import (
    Observation,
    _report_digest,
    build_report,
    compare_ablations,
    load_support_review,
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


def _case(case_id: str = "c1") -> Case:
    return Case.model_validate(
        {
            "case_id": case_id,
            "question": "q",
            "answerable": True,
            "required_kbs": ["kb1"],
            "candidate_kbs": ["kb1"],
            "conversation_group": f"s-{case_id}",
            "source_documents": ["doc1"],
            "split": "smoke",
            "language": "zh",
            "difficulty": "normal",
            "expected_selection": "resolved",
        }
    )


def _qrel(case_id: str = "c1", chunk: str = "chunk1") -> Qrel:
    return Qrel(
        case_id=case_id,
        kb_id="kb1",
        version_id="v1",
        revision_id="r1",
        chunk_id=chunk,
        locator={"kind": "markdown_lines", "start_line": 1, "end_line": 2},
        document_key="doc1",
    )


def _report(
    mode: str,
    *,
    chunk: str = "chunk1",
    split: str = "smoke",
    version: str = "v1",
    digests: list[str] | None = None,
    profiles: list[str] | None = None,
):
    observation = Observation(
        case=_case(),
        predicted_kbs=["kb1"],
        selection_status="resolved",
        retrieved=[
            RetrievedEvidence(kb_id="kb1", version_id=version, revision_id="r1", chunk_id=chunk)
        ],
    )
    return build_report(
        f"rep-{mode}",
        EvaluationDataset(
            manifest_hash=MANIFEST,
            cases_hash=CASES,
            qrels_hash=QRELS,
            split=split,
            licensed=True,
            case_count=1,
        ),
        EvaluationScope(
            published_versions={"kb1": version},
            mode=mode,
            model_digests=digests or [],
            profile_revisions=profiles or [],
        ),
        EvaluationEnvironment(os="test", python="3.12"),
        [observation],
        [],
        [_qrel(chunk=chunk)],
    )[0]


def _prov(report, run_id: str, **overrides) -> object:
    base = dict(
        run_id=run_id,
        source="recorded_fixture",
        service_build={},
        retrieval_config=None,
        pinned_versions=dict(report.scope.published_versions),
        manifest_hash=report.dataset.manifest_hash,
        cases_hash=report.dataset.cases_hash,
        qrels_hash=report.dataset.qrels_hash,
        started_at="2026-11-09T00:00:00Z",
    )
    base.update(overrides)
    return build_provenance(**base).model_copy(update={"report_digest": _report_digest(report)})


@pytest.mark.parametrize(
    ("second_kwargs", "message"),
    [
        ({"split": "holdout"}, "same split"),
        ({"version": "v2"}, "identical published versions"),
        ({"digests": ["sha256:" + "d" * 64]}, "identical model digests"),
        ({"profiles": ["profile-x"]}, "identical profile revisions"),
    ],
)
def test_compare_rejects_each_input_identity_drift(
    second_kwargs: dict[str, object], message: str
) -> None:
    first = _report("keyword", chunk="chunk_a")
    second = _report("fusion", chunk="chunk_b", **second_kwargs)  # type: ignore[arg-type]
    provenances = [_prov(first, "run_a"), _prov(second, "run_b")]
    with pytest.raises(ValueError, match=message):
        compare_ablations([first, second], provenances=provenances)


def test_compare_rejects_a_different_dataset_entirely() -> None:
    first = _report("keyword", chunk="chunk_a")
    second = _report("fusion", chunk="chunk_b").model_copy(
        update={
            "dataset": _report("fusion", chunk="chunk_b").dataset.model_copy(
                update={"manifest_hash": "sha256:" + "f" * 64}
            )
        }
    )
    provenances = [_prov(first, "run_a"), _prov(second, "run_b")]
    with pytest.raises(ValueError, match="identical dataset"):
        compare_ablations([first, second], provenances=provenances)


def test_support_review_rejects_a_non_dict_entry(tmp_path: Path) -> None:
    path = tmp_path / "r.json"
    path.write_text(
        json.dumps(
            {
                "reviewed_by": "r",
                "review_type": "owner_self_check",
                "dataset": {"manifest_hash": MANIFEST, "cases_hash": CASES, "qrels_hash": QRELS},
                "cases": {"c1": "not-an-object"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="must be an object"):
        load_support_review(path)


def test_support_review_rejects_a_non_dict_cases_field(tmp_path: Path) -> None:
    path = tmp_path / "r.json"
    path.write_text(
        json.dumps(
            {
                "reviewed_by": "r",
                "review_type": "owner_self_check",
                "dataset": {"manifest_hash": MANIFEST, "cases_hash": CASES, "qrels_hash": QRELS},
                "cases": {"c1": {"sentences": 1, "supported": 1}},
            }
        )
        .replace('"cases": {"c1"', '"cases_extra": 0, "cases": {"c1"')
        .replace('"sentences": 1', '"sentences": 1, "citations": [], "model_digests": []'),
        encoding="utf-8",
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["cases"] = None
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="cases mapping"):
        load_support_review(path)


def test_http_adapter_reports_capabilities_and_retrieval_config(tmp_path: Path) -> None:
    import httpx

    config = Config.model_validate(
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
    )
    adapter = HTTPAdapter(config, "cred")
    adapter.client = httpx.Client(
        base_url="http://127.0.0.1:9",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json=(
                    {"status": "ok"}
                    if request.url.path == "/healthz"
                    else {"mode": "operational", "retrieval": {"mode": "fusion"}}
                ),
            )
        ),
    )
    identity = adapter.service_identity()
    adapter.close()
    assert identity["identity"]["health"] == {"status": "ok"}
    assert identity["retrieval_config"] == {"mode": "fusion"}


def test_http_adapter_tolerates_unavailable_probe_endpoints(tmp_path: Path) -> None:
    import httpx

    config = Config.model_validate(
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
    )
    adapter = HTTPAdapter(config, "cred")
    adapter.client = httpx.Client(
        base_url="http://127.0.0.1:9",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(503, json={"error": {"code": "X", "message": "y"}})
        ),
    )
    identity = adapter.service_identity()
    adapter.close()
    assert identity == {
        "identity": {"health": None, "capabilities": None},
        "retrieval_config": None,
    }


def test_http_adapter_ignores_a_non_dict_retrieval_hint(tmp_path: Path) -> None:
    import httpx

    config = Config.model_validate(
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
    )
    adapter = HTTPAdapter(config, "cred")
    adapter.client = httpx.Client(
        base_url="http://127.0.0.1:9",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"retrieval": "fusion"})
        ),
    )
    identity = adapter.service_identity()
    adapter.close()
    assert identity["retrieval_config"] is None
