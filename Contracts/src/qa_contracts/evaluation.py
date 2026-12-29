"""Frozen evaluation-report schema (P4 Contract Gate).

The P4 quality stream writes these reports; the acceptance matrix consumes them.
They are deliberately transport-free: a report is a JSON file, never a served
API, so evaluation data cannot become a second, unaudited knowledge surface.

Nothing here may carry credentials, absolute host paths, model weights or
unlicensed source text. ``RetrievedEvidence`` records identities (kb/version/
revision/chunk/locator) rather than copied passages; ``quote`` is optional and
must be a short, already-authorized excerpt the caller chose to publish.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, model_validator

from .base import ID, ContractModel, utc_now

#: Bumped only when a field is removed or its meaning changes.
#: v2 replaced ``EvaluationCaseResult.answer_text`` with ``answer_digest`` +
#: ``answer_chars`` so a report cannot republish grounded corpus prose. A v1
#: report is still readable through :func:`read_report_payload`, which drops the
#: retired field instead of failing ``extra="forbid"``.
EVALUATION_REPORT_VERSION = 2
#: The oldest report version this build can still read.
EVALUATION_MIN_READABLE_VERSION = 1


class FailureCategory(StrEnum):
    """One attribution per case; "none" means the case passed."""

    NONE = "none"
    ROUTING = "routing"
    KEYWORD_RECALL = "keyword_recall"
    VECTOR_RECALL = "vector_recall"
    FUSION = "fusion"
    RERANK = "rerank"
    GENERATION = "generation"
    SUPPORT = "support"
    CITATION = "citation"
    REFUSAL = "refusal"
    RUNTIME = "runtime"
    AUTHORIZATION = "authorization"


class SkippedCase(ContractModel):
    """A planned case that was not executed; the reason is mandatory."""

    case_id: ID
    reason: str = Field(min_length=1)
    blocked_by: Literal["environment", "runtime", "corpus", "budget", "other"] = "other"


class RetrievedEvidence(ContractModel):
    kb_id: ID
    version_id: ID
    revision_id: ID
    chunk_id: ID
    locator: str | None = None
    score: float | None = None
    quote: str | None = Field(default=None, max_length=2000)


class EvaluationCaseResult(ContractModel):
    case_id: ID
    question: str = Field(min_length=1)
    answerable: bool
    required_kb_ids: list[ID] = Field(default_factory=list)
    predicted_kb_ids: list[ID] = Field(default_factory=list)
    retrieved: list[RetrievedEvidence] = Field(default_factory=list)
    #: Identity of the produced answer, never its text. Grounded answer text is
    #: corpus prose; a report is an audit artifact, not a republication channel,
    #: so only a digest plus a length may be recorded. The sole sanctioned way
    #: to carry an excerpt is ``RetrievedEvidence.quote`` (bounded, opt-in).
    answer_digest: str | None = Field(default=None, min_length=1, max_length=128)
    answer_chars: int = Field(default=0, ge=0)
    citation_ids: list[ID] = Field(default_factory=list)
    refused: bool = False
    failure_category: FailureCategory = FailureCategory.NONE
    latency_ms: float | None = Field(default=None, ge=0)
    notes: str = ""

    @model_validator(mode="after")
    def _attribution_is_consistent(self) -> EvaluationCaseResult:
        if self.failure_category is FailureCategory.NONE:
            return self
        cites_without_evidence = (
            self.failure_category is FailureCategory.CITATION and not self.retrieved
        )
        if cites_without_evidence:
            raise ValueError("citation failure needs at least one retrieved evidence row")
        return self


class RecallAtK(ContractModel):
    k: int = Field(ge=1)
    value: float = Field(ge=0.0, le=1.0)


class EvaluationSummary(ContractModel):
    """Aggregate metrics on a fixed, pre-registered definition.

    ``refusal_accuracy`` is reported separately from positive recall: an
    unanswerable case must never be counted as a recall hit.
    """

    answered_cases: int = Field(ge=0)
    unanswerable_cases: int = Field(ge=0)
    positive_recall: list[RecallAtK] = Field(default_factory=list)
    mrr_at_10: float | None = Field(default=None, ge=0.0, le=1.0)
    ndcg_at_10: float | None = Field(default=None, ge=0.0, le=1.0)
    required_kb_recall: float | None = Field(default=None, ge=0.0, le=1.0)
    citation_mechanical_validity: float | None = Field(default=None, ge=0.0, le=1.0)
    refusal_accuracy: float | None = Field(default=None, ge=0.0, le=1.0)
    latency_p50_ms: float | None = Field(default=None, ge=0)
    latency_p95_ms: float | None = Field(default=None, ge=0)


class EvaluationScope(ContractModel):
    """Pinned retrieval/model configuration; no free-text provider URL."""

    published_versions: dict[ID, ID] = Field(default_factory=dict)
    embedding_fingerprints: list[str] = Field(default_factory=list)
    profile_revisions: list[ID] = Field(default_factory=list)
    model_digests: list[str] = Field(default_factory=list)
    policy: str = "local_only"
    mode: Literal["keyword", "vector", "fusion", "fusion_rerank"] = "fusion"


class EvaluationEnvironment(ContractModel):
    os: str = ""
    python: str = ""
    runtime_version: str | None = None
    started_at: AwareDatetime = Field(default_factory=utc_now)
    finished_at: AwareDatetime | None = None
    live: bool = False


class EvaluationDataset(ContractModel):
    manifest_hash: str = Field(min_length=1)
    cases_hash: str = Field(min_length=1)
    qrels_hash: str | None = None
    split: Literal["tuning", "holdout", "smoke"] = "holdout"
    licensed: bool = False
    case_count: int = Field(ge=0)


class EvaluationReport(ContractModel):
    report_version: Literal[2] = EVALUATION_REPORT_VERSION
    report_id: ID
    dataset: EvaluationDataset
    scope: EvaluationScope
    environment: EvaluationEnvironment
    summary: EvaluationSummary
    cases: list[EvaluationCaseResult] = Field(default_factory=list)
    skipped: list[SkippedCase] = Field(default_factory=list)
    #: Empty means nothing was withheld; a non-empty list must match skipped.
    withheld_reason: str = ""

    @model_validator(mode="after")
    def _case_identity_is_unique(self) -> EvaluationReport:
        ids = [case.case_id for case in self.cases] + [case.case_id for case in self.skipped]
        if len(ids) != len(set(ids)):
            raise ValueError("each case_id may appear only once across cases and skipped")
        if self.dataset.case_count != len(self.cases) + len(self.skipped):
            raise ValueError("dataset.case_count must equal executed plus skipped cases")
        if self.summary.answered_cases + self.summary.unanswerable_cases != len(self.cases):
            raise ValueError("summary case counts must cover every executed case")
        return self


#: Every metric a P4 report must contain to be accepted by the matrix.
REQUIRED_REPORT_METRICS = (
    "positive_recall",
    "refusal_accuracy",
    "required_kb_recall",
    "citation_mechanical_validity",
)

#: Fields that must never appear in a report (secrets, host paths).
FORBIDDEN_REPORT_KEYS = ("api_key", "token", "password", "authorization", "credential")

ReportId = Annotated[str, Field(min_length=1)]


def read_report_payload(value: object) -> EvaluationReport:
    """Load a report file, accepting an older on-disk version.

    ``extra="forbid"`` means a v1 report (which still carries the retired
    ``answer_text``) cannot validate as-is. Reading one is a legitimate audit
    action: it must report the old version, not crash, so the retired field is
    dropped and a v1 header is upgraded to the current shape. This is a read
    path only; nothing written back reintroduces answer text.
    """
    from pydantic import ValidationError

    if not isinstance(value, dict):
        raise ValidationError.from_exception_data(
            "EvaluationReport", [{"type": "dict_type", "loc": (), "input": value}]
        )
    payload = dict(value)
    if "report_version" in payload:
        version = payload["report_version"]
        if type(version) is not int:
            raise ValidationError.from_exception_data(
                "EvaluationReport",
                [{"type": "int_type", "loc": ("report_version",), "input": version}],
            )
        if version == EVALUATION_MIN_READABLE_VERSION:
            cases = payload.get("cases")
            if isinstance(cases, list):
                payload["cases"] = [
                    {key: item for key, item in case.items() if key != "answer_text"}
                    if isinstance(case, dict)
                    else case
                    for case in cases
                ]
            payload["report_version"] = EVALUATION_REPORT_VERSION
    return EvaluationReport.model_validate(payload)
