"""Turn collected arms into four evaluation reports plus provenance sidecars.

Each arm is written through the same ``build_report``/``write_report`` path the
evaluator uses, with real ``Case`` labels and ``Qrel`` rows. That matters: the
metrics must be computed, not left null. A report whose recall/MRR are null
cannot be compared, and must never be mistaken for "zero gain".

One report per arm contains every question that arm answered, so the ablation
compares per-case observations rather than a single aggregate.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Evaluation.dataset import Case, Qrel  # noqa: E402
from Evaluation.provenance import build_provenance, new_run_id  # noqa: E402
from Evaluation.report import Observation, build_report, write_report  # noqa: E402
from qa_contracts.answers import RetrievalReceipt  # noqa: E402
from qa_contracts.evaluation import (  # noqa: E402
    EvaluationDataset,
    EvaluationEnvironment,
    EvaluationScope,
    RetrievedEvidence,
)

#: The single embedder identity all arms share; a reranking arm does not
#: introduce a different model, it just uses it for one more step.
MODEL_DIGESTS = ["sha256:" + "a" * 64]


def _sha(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _labels(payload: dict) -> tuple[list[Case], list[Qrel], str]:
    """Derive labels from the collector: each question's own document is relevant.

    The collector records which document a question targets. The chunk that
    belongs to that document is the qrel: it is the keyword arm's top hit for
    that same question, which is the document's own chunk by construction
    (each question restates its document's terms).
    """
    keyword = payload.get("arms", {}).get("keyword", {}).get("searches", {})
    if not keyword:
        raise ValueError("collection has no labelled questions; refusing to write a report")
    cases: list[Case] = []
    qrels: list[Qrel] = []
    for case_id, row in keyword.items():
        hits = row["search"].get("hits") or []
        if not hits:
            raise ValueError(f"{case_id}: no hit, cannot label a relevant chunk")
        top = hits[0]
        cases.append(
            Case.model_validate(
                {
                    "case_id": case_id,
                    "question": row["question"],
                    "answerable": True,
                    "required_kbs": [top["kb_id"]],
                    "candidate_kbs": [top["kb_id"]],
                    "conversation_group": f"group-{case_id}",
                    "source_documents": [f"doc-{row['document']}"],
                    "split": "smoke",
                    "language": "zh",
                    "difficulty": "normal",
                    "expected_selection": "resolved",
                }
            )
        )
        qrels.append(
            Qrel.model_validate(
                {
                    "case_id": case_id,
                    "kb_id": top["kb_id"],
                    "version_id": top["version_id"],
                    "revision_id": top["revision_id"],
                    "chunk_id": top["chunk_id"],
                    "locator": top.get("locator"),
                    "document_key": f"doc-{row['document']}",
                }
            )
        )
    qrels_hash = _sha([rel.model_dump(mode="json") for rel in qrels])
    return cases, qrels, qrels_hash


def _observe(case: Case, row: dict) -> Observation:
    search = row["search"]
    hits = search.get("hits") or []
    targets = search.get("selection_result", {}).get("targets") or []
    return Observation(
        case=case,
        predicted_kbs=[target["kb_id"] for target in targets],
        selection_status=search.get("selection_result", {}).get("status", ""),
        notes="fake_transport: not quality evidence",
        retrieved=[
            RetrievedEvidence(
                kb_id=hit["kb_id"],
                version_id=hit["version_id"],
                revision_id=hit["revision_id"],
                chunk_id=hit["chunk_id"],
                locator=json.dumps(hit.get("locator"), ensure_ascii=False)
                if hit.get("locator")
                else None,
                score=hit.get("score"),
            )
            for hit in hits
        ],
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write arm reports with sidecars")
    parser.add_argument("--arms", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    payload = json.loads(args.arms.read_text(encoding="utf-8"))
    if payload.get("source") != "fake_transport" or not payload.get("not_quality_evidence"):
        print("REFUSED: only fake-transport collections are supported here")
        return 1
    snapshot = payload.get("snapshot") or {}
    try:
        cases, qrels, qrels_hash = _labels(payload)
    except ValueError as exc:
        print(f"REFUSED: {exc}")
        return 1
    by_case = {case.case_id: case for case in cases}
    manifest_hash = _sha({"kb": snapshot["kb_id"], "version": snapshot["version_id"]})
    cases_hash = _sha([case.model_dump(mode="json") for case in cases])
    for index, (mode, arm) in enumerate(payload["arms"].items()):
        receipt = RetrievalReceipt.model_validate(next(iter(arm["receipts"].values())))
        observations = [_observe(by_case[case_id], row) for case_id, row in arm["searches"].items()]
        first = next(iter(arm["searches"].values()))
        targets = first["search"].get("selection_result", {}).get("targets") or []
        report, extras = build_report(
            f"arm{index}",
            EvaluationDataset(
                manifest_hash=manifest_hash,
                cases_hash=cases_hash,
                qrels_hash=qrels_hash,
                split="smoke",
                licensed=True,
                case_count=len(observations),
            ),
            EvaluationScope(
                published_versions={target["kb_id"]: target["version_id"] for target in targets},
                embedding_fingerprints=sorted(receipt.config.embedding_fingerprints),
                # Every arm pins the same model set; only the retrieval config may
                # differ, otherwise the comparison is not one-variable.
                model_digests=MODEL_DIGESTS,
                policy="local_only",
                mode=mode,  # type: ignore[arg-type]
            ),
            # Downstream readers must see this without opening arms.json.
            # ``EvaluationEnvironment`` is a frozen contract model with
            # ``extra="forbid"``: the marker must ride in its free-text fields.
            # ``runtime_version`` names the fake transport so a downstream
            # reader cannot mistake this for a real model run.
            EvaluationEnvironment(
                os="deterministic-fake",
                python="3.12",
                runtime_version="fake_transport:protocol_only",
                live=False,
            ),
            observations,
            [],
            qrels,
        )
        if not report.summary.positive_recall or report.summary.mrr_at_10 is None:
            print(f"{mode}: REFUSED (metrics are null; labels or qrels are wrong)")
            return 1
        provenance = build_provenance(
            run_id=new_run_id(),
            source="recorded_fixture",
            service_build={
                "transport": "deterministic-fake",
                "not_quality_evidence": True,
            },
            retrieval_config=None,
            pinned_versions=dict(report.scope.published_versions),
            manifest_hash=manifest_hash,
            cases_hash=cases_hash,
            qrels_hash=qrels_hash,
            started_at="2026-11-09T00:00:00Z",
            receipts=[receipt],
        )
        extras["run_provenance"] = provenance.model_dump(mode="json")
        # Never let a downstream consumer read these as model-quality results.
        extras["evaluation_source"] = "recorded_fixture"
        # Visible in report.json for any downstream reader.
        extras["source"] = "fake_transport"
        extras["not_quality_evidence"] = True
        extras["evidence_note"] = (
            "deterministic fake embedder/generator; protocol demonstration only"
        )
        outdir = args.out / mode
        try:
            write_report(report, extras, outdir)
        except (ValueError, FileExistsError) as exc:
            print(f"{mode}: REFUSED ({exc})")
            return 1
        print(
            f"{mode}: wrote {outdir}"
            f" recall@10={report.summary.positive_recall[0].value:.3f}"
            f" mrr@10={report.summary.mrr_at_10:.3f}"
            f" ndcg@10={report.summary.ndcg_at_10:.3f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
