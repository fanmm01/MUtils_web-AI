"""Produce validated, redacted P4 reports from case-level observations."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from Evaluation.dataset import Case, Qrel
from Evaluation.metrics import (
    latency_quantiles,
    mrr_at_k,
    ndcg_at_k,
    precision_at_k,
    recall_at_k,
    refusal_metrics,
    selection_precision_recall,
)
from qa_contracts.evaluation import (
    EvaluationCaseResult,
    EvaluationDataset,
    EvaluationEnvironment,
    EvaluationReport,
    EvaluationScope,
    EvaluationSummary,
    FailureCategory,
    RecallAtK,
    RetrievedEvidence,
    SkippedCase,
)


@dataclass(frozen=True)
class Observation:
    case: Case
    predicted_kbs: list[str]
    selection_status: str
    retrieved: list[RetrievedEvidence]
    answer_digest: str | None = None
    answer_chars: int = 0
    citation_ids: tuple[str, ...] = ()
    refused: bool = False
    latency_ms: float | None = None
    search_latency_ms: float | None = None
    answer_latency_ms: float | None = None
    citation_valid: tuple[bool, ...] = ()
    failure: FailureCategory = FailureCategory.NONE
    notes: str = ""
    human_reviewed_citations: int = 0
    human_supported_citations: int = 0
    model_digests: tuple[str, ...] = ()
    profile_revision: str | None = None
    cited_evidence: tuple[RetrievedEvidence, ...] = ()


def _identity(item: RetrievedEvidence) -> tuple[str, str, str, str]:
    return (item.kb_id, item.version_id, item.revision_id, item.chunk_id)


def _strata(observations: list[Observation], qrels: list[Qrel]) -> dict[str, dict[str, Any]]:
    """Per-group recall/refusal values; averages alone hide a weak owner subset."""
    relevant: dict[str, set[tuple[str, str, str, str]]] = defaultdict(set)
    for rel in qrels:
        relevant[rel.case_id].add(rel.identity)
    grouped: dict[str, list[Observation]] = defaultdict(list)
    for observation in observations:
        case = observation.case
        for label in (
            f"language:{case.language}",
            f"difficulty:{case.difficulty}",
            f"kb:{','.join(sorted(case.required_kbs)) or 'unanswerable'}",
        ):
            grouped[label].append(observation)
    result: dict[str, dict[str, Any]] = {}
    for label, rows in sorted(grouped.items()):
        positives = [row for row in rows if row.case.answerable]
        recalls = [
            recall_at_k(
                [_identity(item) for item in row.retrieved],
                relevant[row.case.case_id],
                10,
            )
            for row in positives
        ]
        negatives = [row for row in rows if not row.case.answerable]
        result[label] = {
            "cases": len(rows),
            "answerable": len(positives),
            "recall_at_10": sum(recalls) / len(recalls) if recalls else None,
            "refusal_accuracy": (
                sum(row.refused for row in negatives) / len(negatives) if negatives else None
            ),
            "failed_cases": sum(row.failure is not FailureCategory.NONE for row in rows),
        }
    return result


def summarize(
    observations: list[Observation], qrels: list[Qrel]
) -> tuple[EvaluationSummary, dict[str, Any]]:
    relevant = {
        o.case.case_id: {rel.identity for rel in qrels if rel.case_id == o.case.case_id}
        for o in observations
    }
    positives = [(o, relevant[o.case.case_id]) for o in observations if o.case.answerable]
    for o, refs in positives:
        if not refs:
            raise ValueError(f"{o.case.case_id}: missing positive qrels")
    ranked = [([_identity(item) for item in o.retrieved], refs) for o, refs in positives]
    negative = [o for o in observations if not o.case.answerable]
    all_citation_valid = [valid for o in observations for valid in o.citation_valid]
    citations_reviewed = sum(o.human_reviewed_citations for o in observations)
    supported_sentences = sum(o.human_supported_citations for o in observations)
    refusal = refusal_metrics(
        [o.case.answerable for o in observations], [o.refused for o in observations]
    )
    p50, p95 = latency_quantiles([o.latency_ms for o in observations if o.latency_ms is not None])
    search_p50, search_p95 = latency_quantiles(
        [o.search_latency_ms for o in observations if o.search_latency_ms is not None]
    )
    summary = EvaluationSummary(
        # The frozen contract requires answered + unanswerable == executed, i.e.
        # this field partitions by label (answerable cases). ``completed_answers``
        # and ``refused_answerable_cases`` in extras carry the outcome split so a
        # refused answerable case can never be read as "answered".
        answered_cases=len(positives),
        unanswerable_cases=len(negative),
        positive_recall=[
            RecallAtK(
                k=10, value=sum(recall_at_k(ids, refs, 10) for ids, refs in ranked) / len(ranked)
            )
        ]
        if ranked
        else [],
        mrr_at_10=mrr_at_k(ranked, 10) if ranked else None,
        ndcg_at_10=ndcg_at_k(ranked, 10) if ranked else None,
        required_kb_recall=sum(
            selection_precision_recall(o.predicted_kbs, o.case.required_kbs)[1]
            for o, _ in positives
        )
        / len(positives)
        if positives
        else None,
        citation_mechanical_validity=sum(all_citation_valid) / len(all_citation_valid)
        if all_citation_valid
        else None,
        refusal_accuracy=refusal["refusal_accuracy"],
        latency_p50_ms=p50,
        latency_p95_ms=p95,
    )
    return summary, {
        "latency_definition": "ask completion only; search is separately timed",
        "search_latency_p50_ms": search_p50,
        "search_latency_p95_ms": search_p95,
        "precision_at_10": sum(precision_at_k(ids, refs, 10) for ids, refs in ranked) / len(ranked)
        if ranked
        else None,
        "false_answer_rate": refusal["false_answer_rate"],
        "false_refusal_rate": refusal["false_refusal_rate"],
        "routing_abstention_accuracy": sum(
            o.selection_status == o.case.expected_selection for o in observations
        )
        / len(observations)
        if observations
        else None,
        "selection_precision": sum(
            selection_precision_recall(o.predicted_kbs, o.case.required_kbs)[0]
            for o in observations
        )
        / len(observations)
        if observations
        else None,
        "citation_count": len(all_citation_valid),
        "completed_answers": sum(1 for o in observations if o.case.answerable and not o.refused),
        "refused_answerable_cases": sum(1 for o in observations if o.case.answerable and o.refused),
        "answered_cases_definition": (
            "label partition (answerable cases); see completed_answers for outcomes"
        ),
        "human_citation_reviews": citations_reviewed,
        "human_supported_sentences": supported_sentences,
        "human_support_review_rate": (
            supported_sentences / citations_reviewed if citations_reviewed else None
        ),
        "cross_kb_evidence_coverage": sum(
            len({item.kb_id for item in o.retrieved if item.kb_id in o.case.required_kbs})
            == len(o.case.required_kbs)
            for o, _ in positives
        )
        / len(positives)
        if positives
        else None,
        "quality_gate": "pending human support review",
        "threshold_status": "not accepted without licensed live holdout and human review",
        "strata": _strata(observations, qrels),
    }


def load_support_review(path: Path) -> dict[str, tuple[int, int]]:
    """Read a recorded human per-sentence support review.

    The file is an operator artifact, not something the evaluator can derive:
    ``{"reviewed_by": "...", "cases": {"<case_id>": {"sentences": 6,
    "supported": 6}}}``. A case may only claim review when supported<=sentences,
    and any case missing from the file stays un-reviewed.
    """
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not str(payload.get("reviewed_by", "")).strip():
        raise ValueError("support review must name the reviewer")
    cases = payload.get("cases")
    if not isinstance(cases, dict):
        raise ValueError("support review must contain a cases mapping")
    result: dict[str, tuple[int, int]] = {}
    for case_id, entry in cases.items():
        if not isinstance(entry, dict):
            raise ValueError(f"{case_id}: review entry must be an object")
        sentences, supported = entry.get("sentences"), entry.get("supported")
        if not isinstance(sentences, int) or not isinstance(supported, int):
            raise ValueError(f"{case_id}: sentence and support counts must be integers")
        if sentences < 0 or supported < 0 or supported > sentences:
            raise ValueError(f"{case_id}: supported cannot exceed reviewed sentences")
        result[str(case_id)] = (sentences, supported)
    return result


def apply_support_review(
    observations: list[Observation], review: dict[str, tuple[int, int]]
) -> list[Observation]:
    """Attach recorded human support results; never invent them."""
    unknown = set(review) - {o.case.case_id for o in observations}
    if unknown:
        raise ValueError(f"support review names unexecuted cases: {sorted(unknown)}")
    return [
        replace(
            o,
            human_reviewed_citations=review.get(o.case.case_id, (0, 0))[0],
            human_supported_citations=review.get(o.case.case_id, (0, 0))[1],
        )
        for o in observations
    ]


def _run_fingerprint(report: EvaluationReport) -> str:
    """Hash the observed run, so relabelling one report cannot pass two runs off."""
    payload = [
        {
            "case_id": case.case_id,
            "retrieved": [
                [item.kb_id, item.version_id, item.revision_id, item.chunk_id]
                for item in case.retrieved
            ],
            "citation_ids": list(case.citation_ids),
            "refused": case.refused,
            "answer_digest": case.answer_digest,
            "answer_chars": case.answer_chars,
            "failure": case.failure_category.value,
        }
        for case in report.cases
    ]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    import hashlib

    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def compare_ablations(reports: list[EvaluationReport]) -> dict[str, Any]:
    """Compare one-variable-at-a-time retrieval runs; refuse relabelled duplicates.

    Every report must cover the same dataset hashes, published versions, model
    digests and profile revisions. Only ``scope.mode`` may differ, so a caller
    cannot present the same search twice under two retrieval names. Because the
    mode label alone is attacker-controlled, identical *observed runs* are also
    rejected: relabelling one report leaves its evidence and answers unchanged.
    """
    if len(reports) < 2:
        raise ValueError("ablation comparison requires at least two runs")
    modes = [report.scope.mode for report in reports]
    if len(set(modes)) != len(modes):
        raise ValueError("each ablation run must use a distinct retrieval mode")
    fingerprints = [_run_fingerprint(report) for report in reports]
    if len(set(fingerprints)) != len(fingerprints):
        raise ValueError(
            "ablation runs have identical observations; a relabelled report is not a run"
        )
    first = reports[0]
    for report in reports[1:]:
        if (
            report.dataset.manifest_hash != first.dataset.manifest_hash
            or report.dataset.cases_hash != first.dataset.cases_hash
            or report.dataset.qrels_hash != first.dataset.qrels_hash
        ):
            raise ValueError("ablation runs must use the identical dataset")
        if report.dataset.split != first.dataset.split:
            raise ValueError("ablation runs must use the same split")
        if report.scope.published_versions != first.scope.published_versions:
            raise ValueError("ablation runs must pin identical published versions")
        if report.scope.model_digests != first.scope.model_digests:
            raise ValueError("ablation runs must pin identical model digests")
        if report.scope.profile_revisions != first.scope.profile_revisions:
            raise ValueError("ablation runs must pin identical profile revisions")
    return {
        "modes": modes,
        "runs": {
            report.scope.mode: {
                "recall_at_10": (
                    report.summary.positive_recall[0].value
                    if report.summary.positive_recall
                    else None
                ),
                "mrr_at_10": report.summary.mrr_at_10,
                "ndcg_at_10": report.summary.ndcg_at_10,
                "required_kb_recall": report.summary.required_kb_recall,
                "citation_mechanical_validity": report.summary.citation_mechanical_validity,
                "refusal_accuracy": report.summary.refusal_accuracy,
            }
            for report in reports
        },
        "run_fingerprints": dict(zip(modes, fingerprints, strict=True)),
        "deltas_vs": first.scope.mode,
        "metrics_not_comparable": [
            "latency_p50_ms",
            "latency_p95_ms",
        ],
    } | {
        report.scope.mode: {
            metric: round(value - getattr(first.summary, metric), 6)
            for metric in ("mrr_at_10", "ndcg_at_10", "required_kb_recall")
            if (value := getattr(report.summary, metric)) is not None
            and getattr(first.summary, metric) is not None
        }
        for report in reports[1:]
    }


def build_report(
    report_id: str,
    dataset: EvaluationDataset,
    scope: EvaluationScope,
    environment: EvaluationEnvironment,
    observations: list[Observation],
    skipped: list[SkippedCase],
    qrels: list[Qrel],
) -> tuple[EvaluationReport, dict[str, Any]]:
    summary, extras = summarize(observations, qrels)
    for observation in observations:
        if observation.failure is FailureCategory.CITATION and not (
            observation.retrieved or observation.cited_evidence
        ):
            raise ValueError("citation failure requires an evidence identity")
    rows = [
        EvaluationCaseResult(
            case_id=o.case.case_id,
            question=o.case.question,
            answerable=o.case.answerable,
            required_kb_ids=o.case.required_kbs,
            predicted_kb_ids=o.predicted_kbs,
            retrieved=o.retrieved
            + [
                item
                for item in o.cited_evidence
                if _identity(item) not in {_identity(hit) for hit in o.retrieved}
            ],
            answer_digest=o.answer_digest,
            answer_chars=o.answer_chars,
            citation_ids=list(o.citation_ids),
            refused=o.refused,
            failure_category=o.failure,
            latency_ms=o.latency_ms,
            notes=o.notes,
        )
        for o in observations
    ]
    report = EvaluationReport(
        report_id=report_id,
        dataset=dataset,
        scope=scope,
        environment=environment,
        summary=summary,
        cases=rows,
        skipped=skipped,
        withheld_reason="unexecuted cases documented in skipped" if skipped else "",
    )
    return report, extras


def _answer_digest(answer_text: str) -> str | None:
    """Identity of an answer without storing its prose.

    A report records *which* answer was produced (stable digest) and how long it
    was, never the corpus-derived text itself.
    """
    if not answer_text:
        return None
    import hashlib

    return "sha256:" + hashlib.sha256(answer_text.encode("utf-8")).hexdigest()


def _all_strings(value: object) -> str:
    """Flatten every string value so a secret cannot hide in a free-text field."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(f"{key} {_all_strings(item)}" for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return "\n".join(_all_strings(item) for item in value)
    return ""


def write_report(
    report: EvaluationReport,
    extras: dict[str, Any],
    outdir: Path,
) -> tuple[Path, Path]:
    """Fail on unsafe output; write no source passages or secrets.

    The report DTO has no answer-text field at all: grounded answers are corpus
    prose and a report is an audit artifact, not a republication channel. Only a
    bounded ``RetrievedEvidence.quote`` may be published, and even that is
    rejected here. ``answer_digest``/``answer_chars`` preserve identity without
    copying the text.
    """
    import re

    outdir.mkdir(parents=True, exist_ok=True)
    json_path, md_path = outdir / "report.json", outdir / "report.md"
    payload = report.model_dump(mode="json")
    forbidden = re.compile(
        r"(api[_-]?key|password|credential|authorization|bearer\s|\btoken\b)", re.I
    )
    if any(forbidden.search(str(key)) for key in extras) or any(
        forbidden.search(str(key)) for key in payload
    ):
        raise ValueError("unsafe report field")
    # Secrets can arrive as *values* too (notes, answers, questions): the key-name
    # check above cannot see them. Scan every string value, not just field names.
    if forbidden.search(_all_strings(payload)) or forbidden.search(_all_strings(extras)):
        raise ValueError("report values contain a credential-like secret")
    # An opt-in quotation is not a license to publish raw source text in a report.
    if any(item.get("quote") for case in payload["cases"] for item in case["retrieved"]):
        raise ValueError("reports cannot include copied source excerpts")
    if not report.dataset.licensed and report.environment.live:
        raise ValueError("live report requires approved corpus")
    identity_status = extras.get("model_identity_status")
    if report.environment.live and identity_status not in {"resolved", "not_invoked"}:
        raise ValueError("live report needs verified immutable model identities or no model call")
    if report.environment.live and identity_status == "resolved" and not report.scope.model_digests:
        raise ValueError("live report must pin its model digests")
    if report.environment.live and identity_status == "not_invoked" and report.scope.model_digests:
        raise ValueError("a run with no model call cannot pin model digests")
    if json_path.exists() or md_path.exists():
        raise FileExistsError("evaluation reports are immutable; choose a new output directory")
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# P4-A2 Evaluation",
        "",
        f"Report: {report.report_id}",
        f"Split: {report.dataset.split}; live: {report.environment.live}",
        (
            f"Dataset hashes: {report.dataset.manifest_hash}, "
            f"{report.dataset.cases_hash}, {report.dataset.qrels_hash}"
        ),
        f"Published versions: {report.scope.published_versions}",
        (
            f"Model digests: {report.scope.model_digests}; "
            f"profile revisions: {report.scope.profile_revisions}"
        ),
        f"Environment: {report.environment.os}, Python {report.environment.python}",
        f"Executed: {len(report.cases)}; skipped: {len(report.skipped)}",
        "",
        "## Aggregates",
        "",
    ]
    for name, value in report.summary.model_dump(mode="json").items():
        lines.append(f"- {name}: {value}")
    for name, value in extras.items():
        if name == "strata":
            continue
        lines.append(f"- {name}: {value}")
    strata = extras.get("strata")
    if isinstance(strata, dict):
        lines.extend(["", "## Strata", ""])
        for label, values in strata.items():
            lines.append(f"- {label}: {values}")
    lines.extend(["", "## Case audit", ""])
    for case in report.cases:
        evidence_ids = [
            f"{r.kb_id}/{r.version_id}/{r.revision_id}/{r.chunk_id}" for r in case.retrieved
        ]
        lines.append(
            f"- {case.case_id}: {case.failure_category.value}; KB {case.predicted_kb_ids}; "
            f"evidence {evidence_ids}; "
            f"refused={case.refused}; latency_ms={case.latency_ms}; notes={case.notes}"
        )
    for item in report.skipped:
        lines.append(f"- {item.case_id}: blocked ({item.blocked_by}); {item.reason}")
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, md_path
