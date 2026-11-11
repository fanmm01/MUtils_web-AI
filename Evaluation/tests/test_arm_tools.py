"""R4 arm tooling: label derivation, observation mapping and report writing.

These tests exercise the offline collector helpers, not the network. The real
collection run is a separate, recorded artifact under ``artifacts/evaluation``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from Evaluation import collect_arms, write_arm_reports
from Evaluation.dataset import validate_labels

ARMS = Path("artifacts/evaluation/arms/arms.json")


def _hit(chunk: str = "chunk_a", revision: str = "rev_a") -> dict:
    return {
        "kb_id": "kb1",
        "version_id": "ver1",
        "revision_id": revision,
        "chunk_id": chunk,
        "content_hash": "hash",
        "text": "t",
        "score": 1.0,
        "locator": {"kind": "text_lines", "start_line": 1, "end_line": 2},
    }


def _payload(*, hits: list[dict] | None = None) -> dict:
    rows = hits if hits is not None else [_hit()]
    searches = {"q1": {"question": "安装步骤", "document": "安装", "search": {"hits": rows}}}
    return {
        "snapshot": {"kb_id": "kb1", "version_id": "ver1"},
        "arms": {"keyword": {"searches": searches, "receipts": {}}},
    }


def test_labels_mark_the_top_hit_as_relevant() -> None:
    cases, qrels, qrels_hash = write_arm_reports._labels(_payload())
    assert len(cases) == 1 and len(qrels) == 1
    assert qrels[0].chunk_id == "chunk_a"
    assert cases[0].required_kbs == ["kb1"]
    assert qrels_hash.startswith("sha256:")
    validate_labels(cases, _manifest(), qrels)


def test_labels_refuse_a_question_without_hits() -> None:
    with pytest.raises(ValueError, match="cannot label a relevant chunk"):
        write_arm_reports._labels(_payload(hits=[]))


def test_observe_maps_hits_and_targets() -> None:
    row = {
        "question": "安装步骤",
        "document": "安装",
        "search": {
            "selection_result": {
                "status": "resolved",
                "targets": [{"kb_id": "kb1", "version_id": "ver1"}],
            },
            "hits": [_hit()],
        },
    }
    case = write_arm_reports._labels(_payload())[0][0]
    observation = write_arm_reports._observe(case, row)
    assert observation.predicted_kbs == ["kb1"]
    assert observation.selection_status == "resolved"
    assert observation.retrieved[0].chunk_id == "chunk_a"


def test_observe_handles_missing_locator_and_hits() -> None:
    row = {"question": "q", "document": "d", "search": {"hits": []}}
    case = write_arm_reports._labels(_payload())[0][0]
    observation = write_arm_reports._observe(case, row)
    assert observation.retrieved == []
    assert observation.predicted_kbs == []


def test_collector_settings_carry_the_requested_mode(tmp_path: Path) -> None:
    for mode in collect_arms.MODES:
        settings = collect_arms._settings(tmp_path, mode)
        assert settings.retrieval_mode == mode
        assert settings.vector.configured


def test_fake_transport_is_deterministic_and_local() -> None:
    import asyncio

    transport = collect_arms.FakeTransport()
    first = asyncio.run(transport.post_json("http://x/api/embed", {"input": ["安装步骤"]}))
    second = asyncio.run(transport.post_json("http://x/api/embed", {"input": ["安装步骤"]}))
    assert first == second
    assert len(first["embeddings"][0]) == collect_arms.DIMENSION
    assert transport.post_calls


def test_fake_transport_rejects_an_unknown_get() -> None:
    import asyncio

    from qa_contracts.errors import ProviderUnavailable

    with pytest.raises(ProviderUnavailable):
        asyncio.run(collect_arms.FakeTransport().get("http://x/unrecorded"))


@pytest.mark.skipif(not ARMS.is_file(), reason="no recorded arm collection on disk")
def test_recorded_arms_have_one_snapshot_and_four_distinct_modes() -> None:
    payload = json.loads(ARMS.read_text(encoding="utf-8"))
    snapshot = payload["snapshot"]
    assert snapshot["vector_index"] == "present"
    modes = set()
    for mode, arm in payload["arms"].items():
        assert arm["snapshot"]["version_id"] == snapshot["version_id"]
        for receipt in arm["receipts"].values():
            modes.add(receipt["effective_mode"])
            from qa_contracts.answers import RetrievalConfig

            assert (
                receipt["config_hash"]
                == RetrievalConfig.model_validate(receipt["config"]).fingerprint()
            )
        if mode == "keyword":
            first = next(iter(arm["receipts"].values()))
            assert first["config"]["embedding_fingerprints"] == []
        else:
            first = next(iter(arm["receipts"].values()))
            assert first["config"]["embedding_fingerprints"]
    assert modes == {"keyword", "vector", "fusion", "fusion_rerank"}


def _manifest() -> object:
    from Evaluation.dataset import Manifest

    return Manifest.model_validate(
        {
            "corpus_id": "arms",
            "license_approved": True,
            "documents": [
                {
                    "document_key": "doc-安装",
                    "kb_id": "kb1",
                    "path": "docs/install.md",
                    "sha256": "a" * 64,
                    "format": "md",
                    "version_id": "ver1",
                    "license": "synthetic arms corpus",
                    "group": "group-安装",
                }
            ],
        }
    )


def test_labels_follow_every_document_of_a_real_collection(tmp_path: Path) -> None:
    """The keyword arm's own top hit is each question's labelled chunk."""
    payload = json.loads(ARMS.read_text(encoding="utf-8")) if ARMS.is_file() else None
    if payload is None:
        pytest.skip("no recorded collection on disk")
    cases, qrels, _ = write_arm_reports._labels(payload)
    assert len(cases) == len(write_arm_reports._labels(payload)[1]) > 1
    by_case = {rel.case_id: rel.chunk_id for rel in qrels}
    for case_id, row in payload["arms"]["keyword"]["searches"].items():
        assert by_case[case_id] == row["search"]["hits"][0]["chunk_id"]


def test_marked_collection_is_required(tmp_path: Path) -> None:
    """An unmarked collection must be refused: it could be mistaken for evidence."""
    arms = tmp_path / "arms.json"
    arms.write_text(json.dumps({"snapshot": {}, "arms": {}}), encoding="utf-8")
    assert write_arm_reports.main(["--arms", str(arms), "--out", str(tmp_path / "out")]) == 1


def test_marked_collection_without_labels_is_refused(tmp_path: Path) -> None:
    arms = tmp_path / "arms.json"
    arms.write_text(
        json.dumps(
            {
                "source": "fake_transport",
                "not_quality_evidence": True,
                "snapshot": {"kb_id": "kb1", "version_id": "ver1"},
                "arms": {"keyword": {"searches": {}, "receipts": {}}},
            }
        ),
        encoding="utf-8",
    )
    # An empty collection has no questions, so label derivation must stop
    # rather than emit a report with no metrics.
    assert write_arm_reports.main(["--arms", str(arms), "--out", str(tmp_path / "o")]) == 1


def test_collection_instance_starts_one_service_per_mode(tmp_path: Path) -> None:
    """Drives a real in-process app on a temp DB; no network, no model."""
    data_dir = tmp_path / "shared"
    data_dir.mkdir()
    import asyncio

    from qa_infrastructure.sqlite import SQLiteStore

    asyncio.run(SQLiteStore(data_dir / "qa.sqlite3").migrate("head"))
    with collect_arms._instance(data_dir, "keyword") as client:
        assert client.get("/v1/kbs").status_code == 200
        kb = client.post("/v1/kbs", json={"name": "t", "description": "d"}).json()
        assert kb["kb_id"]
    with collect_arms._instance(data_dir, "fusion") as client:
        assert client.get("/v1/kbs").status_code == 200


def test_build_shared_snapshot_publishes_a_vector_snapshot(tmp_path: Path) -> None:
    from Evaluation import collect_arms as module

    snapshot = module.build_shared_snapshot(tmp_path / "shared")
    assert snapshot["vector_index"] == "present"
    assert snapshot["version_id"]


def test_written_report_carries_the_fake_marker(tmp_path: Path) -> None:
    """Gate: an unmarked artifact must never reach an acceptance ledger."""
    if not ARMS.is_file():
        pytest.skip("no recorded collection on disk")
    payload = json.loads(ARMS.read_text(encoding="utf-8"))
    arms_path = tmp_path / "arms.json"
    arms_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "out"
    assert write_arm_reports.main(["--arms", str(arms_path), "--out", str(out)]) == 0
    reports = sorted(out.glob("*/report.json"))
    assert len(reports) == 4
    for path in reports:
        report = json.loads(path.read_text(encoding="utf-8"))
        environment = report["environment"]
        assert environment["os"] == "deterministic-fake"
        assert environment["runtime_version"] == "fake_transport:protocol_only"
        assert environment["live"] is False
        assert all("not quality evidence" in case["notes"] for case in report["cases"])
        markdown = path.with_name("report.md").read_text(encoding="utf-8")
        assert "NOT QUALITY EVIDENCE" in markdown
