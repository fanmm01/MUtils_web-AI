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
from Evaluation.provenance import RunProvenance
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
    human_review_type: str = ""
    model_digests: tuple[str, ...] = ()
    profile_revision: str | None = None
    cited_evidence: tuple[RetrievedEvidence, ...] = ()
    #: Server-issued receipt observed for this case, if the server provides one.
    retrieval_receipt: Any | None = None
    answer_mode: str | None = None
    answer_status: str | None = None
    source_evidence: tuple[RetrievedEvidence, ...] = ()
    source_valid: tuple[bool, ...] = ()


def _identity(item: RetrievedEvidence) -> tuple[str, str, str, str]:
    return (item.kb_id, item.version_id, item.revision_id, item.chunk_id)


def _quality_refused(observation: Observation) -> bool:
    """No organized answer is a quality abstention even if processing completed."""
    return observation.refused or observation.answer_mode in {"source_only", "refused"}


def _complete_answer(observation: Observation) -> bool:
    return (
        observation.case.answerable
        and not _quality_refused(observation)
        and observation.answer_mode in {None, "organized"}
        and observation.answer_status in {None, "completed"}
        and observation.failure is FailureCategory.NONE
    )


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
                sum(_quality_refused(row) for row in negatives) / len(negatives)
                if negatives else None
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
        [o.case.answerable for o in observations], [_quality_refused(o) for o in observations]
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
        "completed_answers": sum(_complete_answer(o) for o in observations),
        "refused_answerable_cases": sum(
            o.case.answerable and _quality_refused(o) for o in observations
        ),
        "answer_modes": {o.case.case_id: o.answer_mode for o in observations},
        "answer_mode_counts": {
            mode: sum(o.answer_mode == mode for o in observations)
            for mode in ("organized", "partial", "source_only", "refused")
        },
        "source_only_answers": sum(o.answer_mode == "source_only" for o in observations),
        "partial_answers": sum(o.answer_mode == "partial" for o in observations),
        "completed_definition": "complete organized or legacy answer without evaluation failure",
        "source_mechanical_validity": (
            sum(valid for o in observations for valid in o.source_valid)
            / sum(len(o.source_valid) for o in observations)
            if any(o.source_valid for o in observations) else None
        ),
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


def _review_citations(observation: Observation) -> list[list[str]]:
    return [list(row) for row in sorted({_identity(item) for item in observation.cited_evidence})]


def load_support_review(path: Path) -> dict[str, Any]:
    """Validate an independently recorded review against immutable identities.

    A legacy case-id-only review is never accepted: its scores could be reused
    after the answer, model or cited evidence changed (review E3).
    """
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not str(payload.get("reviewed_by", "")).strip():
        raise ValueError("support review must name the reviewer")
    if payload.get("review_type") not in {"owner_self_check", "independent_blind"}:
        raise ValueError("support review must declare its review_type")
    dataset = payload.get("dataset")
    if not isinstance(dataset, dict) or any(
        not isinstance(dataset.get(key), str) or not dataset[key].startswith("sha256:")
        for key in ("manifest_hash", "cases_hash", "qrels_hash")
    ):
        raise ValueError("support review requires immutable dataset hashes")
    cases = payload.get("cases")
    if not isinstance(cases, dict):
        raise ValueError("support review must contain a cases mapping")
    for case_id, entry in cases.items():
        if not isinstance(case_id, str) or not case_id.strip():
            raise ValueError("support review case_id must be nonempty")
        if not isinstance(entry, dict):
            raise ValueError(f"{case_id}: review entry must be an object")
        sentences, supported = entry.get("sentences"), entry.get("supported")
        # ``bool`` is an ``int`` subclass but never a sentence count (review E4).
        if type(sentences) is not int or type(supported) is not int:
            raise ValueError(f"{case_id}: sentence and support counts must be integers")
        if sentences < 0 or supported < 0 or supported > sentences:
            raise ValueError(f"{case_id}: supported cannot exceed reviewed sentences")
        digest = entry.get("answer_digest")
        if digest is not None and not (isinstance(digest, str) and digest.startswith("sha256:")):
            raise ValueError(f"{case_id}: invalid answer digest")
        citations, models = entry.get("citations"), entry.get("model_digests")
        if not isinstance(citations, list) or not isinstance(models, list):
            raise ValueError(f"{case_id}: review requires citation and model identities")
        if any(
            not isinstance(row, list)
            or len(row) != 4
            or any(not isinstance(item, str) or not item for item in row)
            for row in citations
        ):
            raise ValueError(f"{case_id}: invalid citation identity")
        if any(not isinstance(item, str) or not item.startswith("sha256:") for item in models):
            raise ValueError(f"{case_id}: invalid model identity")
        if entry.get("profile_revision") is not None and not isinstance(
            entry["profile_revision"], str
        ):
            raise ValueError(f"{case_id}: invalid profile revision")
    return payload


def apply_support_review(
    observations: list[Observation],
    review: dict[str, Any],
    *,
    dataset_manifest_hash: str,
    dataset_cases_hash: str,
    dataset_qrels_hash: str | None,
) -> list[Observation]:
    """Attach only scores whose dataset, answer and model identity all match."""
    if not isinstance(review, dict) or not isinstance(review.get("dataset"), dict):
        raise ValueError("legacy case-id-only support reviews cannot be reused")
    expected = {
        "manifest_hash": dataset_manifest_hash,
        "cases_hash": dataset_cases_hash,
        "qrels_hash": dataset_qrels_hash,
    }
    if review["dataset"] != expected:
        raise ValueError("support review dataset identity differs from this run")
    cases = review.get("cases")
    if not isinstance(cases, dict):
        raise ValueError("support review must contain a cases mapping")
    unknown = set(cases) - {o.case.case_id for o in observations}
    if unknown:
        raise ValueError(f"support review names unexecuted cases: {sorted(unknown)}")
    result: list[Observation] = []
    for observation in observations:
        entry = cases.get(observation.case.case_id)
        if entry is None:
            result.append(observation)
            continue
        if (
            entry.get("answer_digest") != observation.answer_digest
            or entry.get("citations") != _review_citations(observation)
            or entry.get("model_digests") != sorted(observation.model_digests)
            or entry.get("profile_revision") != observation.profile_revision
        ):
            raise ValueError(
                f"{observation.case.case_id}: support review answer, citation or model"
                " identity changed"
            )
        result.append(
            replace(
                observation,
                human_reviewed_citations=entry["sentences"],
                human_supported_citations=entry["supported"],
                human_review_type=review.get("review_type", ""),
            )
        )
    return result


def _report_digest(report: EvaluationReport) -> str:
    """Bind a run provenance sidecar to the complete serialized report."""
    import hashlib

    content = json.dumps(
        report.model_dump(mode="json"),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def _assert_receipt_matches_observations(
    report: EvaluationReport, provenance: RunProvenance
) -> None:
    """A receipt must agree with facts the report can be checked against.

    The receipt says "keyword ran with no vectors"; the observed run must then
    show no vector fingerprint. Claiming fusion without a fingerprint, or
    reranking without a reranker binding, is a contradiction even if the
    receipt's own ``config_hash`` is internally consistent.
    """
    declared = provenance.retrieval_config
    fingerprints = declared.get("embedding_fingerprints") or []
    rerank_enabled = bool(declared.get("rerank_enabled"))
    rerank_digest = declared.get("rerank_model_digest")
    observed_fingerprints = set(report.scope.embedding_fingerprints)

    if fingerprints and not set(fingerprints) <= observed_fingerprints:
        raise ValueError("receipt declares embedding fingerprints the report never observed")
    if not fingerprints and observed_fingerprints:
        raise ValueError("report observed vector fingerprints but the receipt declares none")
    if rerank_enabled:
        if not rerank_digest:
            raise ValueError("reranking receipt requires a reranker model digest")
        if not report.scope.model_digests or any(
            not str(digest).startswith("sha256:") for digest in report.scope.model_digests
        ):
            raise ValueError("reranking receipt requires observed model digests")
    elif rerank_digest:
        raise ValueError("receipt names a reranker while reranking is disabled")


def _observation_signature(report: EvaluationReport) -> tuple[object, ...]:
    """Per-case observed retrieval/answer outcome, ignoring summary formatting."""
    return tuple(
        (
            case.case_id,
            tuple(
                sorted((r.kb_id, r.version_id, r.revision_id, r.chunk_id) for r in case.retrieved)
            ),
            tuple(sorted(case.citation_ids)),
            case.refused,
            case.failure_category.value,
            case.answer_digest,
        )
        for case in report.cases
    )


def compare_ablations(
    reports: list[EvaluationReport], *, provenances: list[RunProvenance] | None = None
) -> dict[str, Any]:
    """Compare retrieval modes on identical inputs; never certify by label alone.

    Provenance travels *with* a report, so it is a caller-supplied declaration,
    not a trusted root. Two layers are kept separate:

    * unverified (today): a server-issued run receipt does not exist, so equal
      observations across differently labelled arms are rejected as a relabelled
      duplicate, and genuinely different observations are returned marked
      ``provenance_verified: False`` -- usable as an observation, not as proof
      that the modes were really different.
    * verified (BLOCKED): only a server-signed receipt could establish that two
      equal-observation arms were independent zero-gain runs.
    """
    if len(reports) < 2:
        raise ValueError("ablation comparison requires at least two runs")
    modes = [report.scope.mode for report in reports]
    if len(set(modes)) != len(modes):
        raise ValueError("each ablation run must use a distinct retrieval mode")
    if provenances is not None and len(provenances) != len(reports):
        raise ValueError("every report needs exactly one provenance record")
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

    signatures = [_observation_signature(report) for report in reports]
    identical = len(set(signatures)) == 1
    if provenances is None:
        raise ValueError(
            "ablation requires a provenance sidecar for every report; without one,"
            " differently labelled copies cannot be distinguished from separate runs"
        )
    for report, prov in zip(reports, provenances, strict=True):
        if prov.report_digest != _report_digest(report):
            raise ValueError("run provenance does not match report contents")
        if prov.pinned_versions != report.scope.published_versions or (
            prov.dataset_manifest_hash,
            prov.dataset_cases_hash,
            prov.dataset_qrels_hash,
        ) != (report.dataset.manifest_hash, report.dataset.cases_hash, report.dataset.qrels_hash):
            raise ValueError("run provenance does not match report dataset or published versions")
        if (prov.source == "live_http") != report.environment.live:
            raise ValueError("run provenance source does not match report environment")
    if len({prov.run_id for prov in provenances}) != len(provenances):
        raise ValueError("ablation arms must have distinct run identities")
    # A receipt is the only server-authenticated evidence of the mode. It must
    # exist, round-trip the contract, agree with the report's own label, and be
    # consistent with the observable facts of the run (scope vector refs,
    # binding roles). A bare "server_reported" string proves nothing.
    per_run_receipts = [prov.observed_receipt_ids() for prov in provenances]
    verified = all(
        prov.mode_verification == "server_reported" and identities and "unused" not in identities
        for prov, identities in zip(provenances, per_run_receipts, strict=True)
    )
    seen_receipts: set[str] = set()
    for identities in per_run_receipts:
        if seen_receipts.intersection(identities):
            raise ValueError("ablation arms must not reuse one server receipt")
        seen_receipts.update(identities)
    for report, prov, identities in zip(reports, provenances, per_run_receipts, strict=True):
        if not identities:
            # An unverified arm makes no claim, so there is nothing to cross-check.
            # It may still be compared as a layer-1 observation (below).
            continue
        if prov.retrieval_mode != report.scope.mode:
            raise ValueError("server receipt mode disagrees with the report's declared mode")
        _assert_receipt_matches_observations(report, prov)
    if identical:
        # Without an unforgeable receipt, equal observations cannot distinguish
        # two real retrieval modes from one run relabelled twice.
        raise ValueError(
            "relabelled duplicate: identical observations with self-declared or"
            " unverified provenance cannot prove distinct retrieval modes"
        )
    # Zero gain is legitimate only when the arms differ observably but every
    # reported metric lands on the same value; identical observations are not a
    # measurement at all (rejected above).
    metric_keys = (
        "positive_recall",
        "mrr_at_10",
        "ndcg_at_10",
        "required_kb_recall",
        "citation_mechanical_validity",
        "refusal_accuracy",
    )
    same_metrics = all(
        getattr(report.summary, key) == getattr(first.summary, key)
        for key in metric_keys
        for report in reports[1:]
    )
    zero_gain = (
        {
            "status": "zero_gain_observation",
            "arms": [report.scope.mode for report in reports],
            "provenance_verified": verified,
            "counts_toward_ablation": False,
            "note": "distinct observations, identical aggregate metrics",
        }
        if same_metrics
        else None
    )
    return {
        "modes": modes,
        "provenance_verified": verified,
        "not_a_verified_ablation": not verified,
        "ablation_verification": (
            "verified by server retrieval receipts"
            if verified
            else "blocked: no server-issued run receipt exists"
        ),
        "retrieval_receipts": {
            mode: prov.retrieval_receipt_id for mode, prov in zip(modes, provenances, strict=True)
        },
        "receipt_ids": dict(zip(modes, per_run_receipts, strict=True)),
        "zero_gain_observation": zero_gain,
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
        "run_fingerprints": {
            mode: prov.fingerprint() for mode, prov in zip(modes, provenances, strict=True)
        },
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
            observation.retrieved or observation.cited_evidence or observation.source_evidence
        ):
            raise ValueError("citation failure requires an evidence identity")
    rows = [
        EvaluationCaseResult(
            case_id=o.case.case_id,
            question=o.case.question,
            answerable=o.case.answerable,
            required_kb_ids=o.case.required_kbs,
            predicted_kb_ids=o.predicted_kbs,
            retrieved=o.retrieved + list({
                _identity(item): item
                for item in (*o.cited_evidence, *o.source_evidence)
                if _identity(item) not in {_identity(hit) for hit in o.retrieved}
            }.values()),
            answer_digest=o.answer_digest,
            answer_chars=o.answer_chars,
            citation_ids=list(o.citation_ids),
            refused=_quality_refused(o),
            failure_category=o.failure,
            latency_ms=o.latency_ms,
            notes=(
                f"answer_mode={o.answer_mode}; {o.notes}".rstrip("; ")
                if o.answer_mode is not None else o.notes
            ),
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


#: Only the evaluator's own fixed enum values are exempt from the value scan.
#: A field *name* is never sufficient: ``extras`` is caller-controlled, so
#: ``extras={"status": "Bearer ..."}`` must still be rejected (review 5e).
_ENUM_VALUES = frozenset(
    {
        "keyword",
        "vector",
        "fusion",
        "fusion_rerank",
        "resolved",
        "no_match",
        "needs_clarification",
        "pending",
        "completed",
        "organized",
        "partial",
        "source_only",
        "refused",
        "failed",
        "cancelled",
        "none",
        "routing",
        "keyword_recall",
        "vector_recall",
        "rerank",
        "generation",
        "support",
        "citation",
        "refusal",
        "runtime",
        "authorization",
        "local_only",
        "configured",
        "local",
        "configured_remote",
        "tuning",
        "holdout",
        "smoke",
        "unverified",
        "server_reported",
        "not_applicable",
        "owner_self_check",
        "independent_blind",
    }
)


def _non_enum_strings(value: object) -> str:
    """Flatten strings, dropping only values that are exact known enum members.

    Skipping by *field name* let a caller hide a credential in ``extras.status``;
    skipping by value keeps the legitimate ``failure_category="authorization"``
    writable without exempting arbitrary text.
    """
    if isinstance(value, dict):
        return "\n".join(_non_enum_strings(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return "\n".join(_non_enum_strings(item) for item in value)
    if isinstance(value, str):
        return "" if value in _ENUM_VALUES else value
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

    json_path, md_path = outdir / "report.json", outdir / "report.md"
    provenance_path = outdir / "provenance.json"
    payload = report.model_dump(mode="json")
    forbidden_key = re.compile(r"(?:api[_-]?key|password|credential|authorization|token)", re.I)
    if any(forbidden_key.search(str(key)) for key in extras) or any(
        forbidden_key.search(str(key)) for key in payload
    ):
        raise ValueError("unsafe report field")
    # Only recognizable credential *shapes* are secrets: an ordinary question
    # containing "password" and the authorization enum stay writable, while a
    # token in any value (including caller-provided extras) is rejected. A bare
    # 20+ char token must contain a non-hex letter and must not be one of the
    # evaluator's own identifiers (run id, source label, digest).
    credential = re.compile(
        r"(?:Bearer\s+\S{6,}"
        r"|(?:api[_-]?key|access[_-]?key|secret|token|password|passwd|credential)"
        r"\s*(?:[:=]|\s+is\s+)\s*\S{6,}"
        r"|(?:sk|ghp|gho|github_pat|xox[abp])[_-][A-Za-z0-9_-]{10,}"
        r"|(?<![A-Za-z0-9_-])"
        r"(?!(?:run_|recorded_fixture|live_http|sha256:|ver_|kb_|rev_|doc_|chunk_|receipt_|answer_|session_|profile_|job_|issue_|feedback_|binding_|segment_|generation_|call_|discovery_|scope_|preview_)[A-Za-z0-9_:.-]*)"
        r"(?=[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-]))"
        r"(?=[A-Za-z0-9_-]*[g-zG-Z_-])[A-Za-z0-9_-]{20,})",
        re.I,
    )
    if credential.search(_non_enum_strings(payload)) or credential.search(
        _non_enum_strings(extras)
    ):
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
    if json_path.exists() or md_path.exists() or provenance_path.exists():
        raise FileExistsError("evaluation reports are immutable; choose a new output directory")
    claimed = extras.get("run_provenance")
    provenance = RunProvenance.model_validate(claimed) if claimed is not None else None
    if provenance is not None:
        if provenance.pinned_versions != report.scope.published_versions:
            raise ValueError("run provenance does not match published versions")
        provenance_dataset = (
            provenance.dataset_manifest_hash,
            provenance.dataset_cases_hash,
            provenance.dataset_qrels_hash,
        )
        report_dataset = (
            report.dataset.manifest_hash,
            report.dataset.cases_hash,
            report.dataset.qrels_hash,
        )
        if provenance_dataset != report_dataset:
            raise ValueError("run provenance does not match dataset hashes")
        provenance = provenance.model_copy(update={"report_digest": _report_digest(report)})
    # Nothing above may touch the filesystem: a rejected report must not leave an
    # empty output directory behind (review 5e).
    outdir.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = ["# P4-A2 Evaluation", ""]
    if extras.get("not_quality_evidence") or extras.get("source") == "fake_transport":
        # A deterministic fake transport can produce self-consistent receipts
        # without ever touching a real model. Anyone reading the Markdown alone
        # must see that this is protocol evidence, never quality evidence.
        lines.extend(
            [
                "> **NOT QUALITY EVIDENCE.** This report was produced by a",
                "> deterministic fake embedder/generator transport. It demonstrates",
                "> protocol and receipt wiring only; it does not measure model quality",
                "> or retrieval effectiveness.",
                "",
            ]
        )
    lines.extend(
        [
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
    )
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
    if provenance is not None:
        # The sidecar is what lets ``--compare`` verify a run; a report written
        # without it could never be used as an ablation arm (review 01-①).
        provenance_path.write_text(
            json.dumps(provenance.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return json_path, md_path
