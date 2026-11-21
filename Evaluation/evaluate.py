"""Offline recorded or explicitly authorized live HTTP evaluation.

A recorded run proves the evaluator, not model quality. Live runs never install
models, publish versions or obtain credentials from datasets. Search does not
expose a per-request ablation switch: each mode needs a separately configured
and independently recorded adapter; no run is relabelled as another mode.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from Evaluation.analyze_corpus import analyze_corpus
from Evaluation.dataset import (
    Case,
    Qrel,
    digest,
    load_cases,
    load_manifest,
    load_qrels,
    validate_labels,
)
from Evaluation.provenance import RunProvenance, build_provenance, new_run_id
from Evaluation.report import (
    Observation,
    _answer_digest,
    apply_support_review,
    build_report,
    compare_ablations,
    load_support_review,
    write_report,
)
from qa_contracts.answers import (
    Answer,
    AnswerTerminal,
    AskResponse,
    CitationDetail,
    SearchResult,
)
from qa_contracts.evaluation import (
    EvaluationDataset,
    EvaluationEnvironment,
    EvaluationScope,
    FailureCategory,
    RetrievedEvidence,
    SkippedCase,
)
from qa_contracts.knowledge import Snapshot, SnapshotState
from qa_contracts.models import ModelRole
from qa_contracts.selection import SelectionStatus


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manifest: Path
    cases: Path
    qrels: Path
    split: str = Field(pattern="^(tuning|holdout|smoke)$")
    published_versions: dict[str, str] = Field(min_length=1)
    mode: str = Field(pattern="^(keyword|vector|fusion|fusion_rerank)$")
    policy: str = "local_only"
    selection_mode: str = Field(default="auto", pattern="^(auto|oracle)$")
    profile_id: str | None = None
    base_url: str | None = None
    recording: Path | None = None
    outdir: Path
    report_id: str = Field(min_length=1)
    max_cases: int = Field(default=0, ge=0)
    corpus_root: Path | None = None
    support_review: Path | None = None
    #: Free-text operator note kept in the fixture (e.g. re-run prerequisites).
    #: Declared here so the documented fixtures validate instead of failing on
    #: ``extra="forbid"`` (review N9).
    note: str = ""

    @model_validator(mode="after")
    def exclusive_source(self) -> Config:
        if bool(self.base_url) == bool(self.recording):
            raise ValueError("set exactly one of base_url (live) or recording (fake)")
        if self.policy != "local_only":
            raise ValueError("only local_only is supported by this evaluation runner")
        if self.selection_mode == "oracle" and self.mode != "keyword":
            raise ValueError("oracle comparison currently supports keyword snapshots only")
        if self.base_url and (self.corpus_root is None or self.profile_id is None):
            raise ValueError("live evaluation requires corpus_root and an inference profile")
        if self.recording is not None and self.corpus_root is not None:
            raise ValueError("recorded fixtures must not be given a live corpus root")
        return self


class Adapter(Protocol):
    def search(self, case: Case, config: Config) -> tuple[SearchResult, float]: ...
    def answer(self, case: Case, config: Config) -> tuple[Answer, float]: ...
    def citation(self, answer_id: str, citation_id: str) -> CitationDetail: ...
    def snapshot(self, version_id: str) -> Snapshot: ...
    def profile_revision(self, profile_id: str) -> str | None: ...
    def service_identity(self) -> dict[str, Any]: ...


def _selection(case: Case, config: Config) -> dict[str, Any]:
    if config.selection_mode == "auto":
        return {"mode": "auto", "candidate_kb_ids": case.candidate_kbs}
    if config.selection_mode == "oracle" and not case.answerable:
        raise ValueError("oracle comparison is only defined for answerable cases")
    return {
        "mode": "explicit",
        "targets": [
            {"kb_id": kb, "version_id": config.published_versions[kb]} for kb in case.required_kbs
        ],
    }


def _body(case: Case, config: Config) -> dict[str, Any]:
    return {
        "question": case.question,
        "selection": _selection(case, config),
        "inference": {"policy": config.policy, "profile_id": config.profile_id},
    }


class HTTPAdapter:
    def __init__(self, config: Config, credential: str) -> None:
        if not config.base_url or not credential:
            raise ValueError("explicit server and credential required")
        if config.mode not in {"keyword", "fusion"}:
            raise ValueError(
                "the public search API exposes keyword+fusion only; other modes"
                " need a separately instrumented adapter"
            )
        # No remote or externally configured inference in the default evaluator.
        parsed = httpx.URL(config.base_url)
        if parsed.scheme != "http" or parsed.host not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("live evaluator only accepts local HTTP endpoints")
        self.client = httpx.Client(
            base_url=config.base_url,
            timeout=120,
            headers={"Authorization": f"Bearer {credential}"},
            trust_env=False,
            follow_redirects=False,
        )

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self.client.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()

    def search(self, case: Case, config: Config) -> tuple[SearchResult, float]:
        start = time.monotonic()
        raw = self._request("POST", "/v1/search", json=_body(case, config) | {"top_k": 10})
        return SearchResult.model_validate(raw), (time.monotonic() - start) * 1000

    def answer(self, case: Case, config: Config) -> tuple[Answer, float]:
        start = time.monotonic()
        payload = _body(case, config) | {"wait_seconds": 120}
        answer = AskResponse.model_validate(self._request("POST", "/v1/ask", json=payload))
        if answer.handle:
            answer_id = answer.handle.answer_id
            for _ in range(120):
                current = Answer.model_validate(self._request("GET", f"/v1/answers/{answer_id}"))
                if current.status != AnswerTerminal.PENDING:
                    return current, (time.monotonic() - start) * 1000
                time.sleep(1)
            raise RuntimeError("answer did not reach a durable terminal state")
        if answer.answer is None or answer.answer.status == AnswerTerminal.PENDING:
            raise RuntimeError("answer did not reach a durable terminal state")
        return answer.answer, (time.monotonic() - start) * 1000

    def citation(self, answer_id: str, citation_id: str) -> CitationDetail:
        return CitationDetail.model_validate(
            self._request("GET", f"/v1/answers/{answer_id}/citations/{citation_id}")
        )

    def snapshot(self, version_id: str) -> Snapshot:
        return Snapshot.model_validate(self._request("GET", f"/v1/versions/{version_id}"))

    def profile_revision(self, profile_id: str) -> str | None:
        """Resolve the profile's current immutable revision id, not the profile id."""
        body = self._request("GET", f"/v1/inference-profiles/{profile_id}")
        revision = body.get("revision") if isinstance(body, dict) else None
        return str(revision) if revision else None

    def service_identity(self) -> dict[str, Any]:
        """What the server reports about itself, for run provenance.

        Only facts the server publishes are used. ``retrieval_config`` is absent
        from every public response today, so it stays ``None`` and the run is
        recorded as ``unverified`` rather than labelled from the local config.
        """
        identity: dict[str, Any] = {}
        try:
            identity["health"] = self._request("GET", "/healthz")
        except (httpx.HTTPError, ValueError):
            identity["health"] = None
        try:
            capabilities = self._request("GET", "/v1/capabilities")
            identity["capabilities"] = capabilities
        except (httpx.HTTPError, ValueError):
            identity["capabilities"] = None
        retrieval_config = None
        if isinstance(identity.get("capabilities"), dict):
            candidate = identity["capabilities"].get("retrieval")
            if isinstance(candidate, dict):
                retrieval_config = candidate
        return {"identity": identity, "retrieval_config": retrieval_config}

    def close(self) -> None:
        self.client.close()


class RecordedAdapter:
    """Explicitly synthetic/recorded protocol; no application network calls."""

    def __init__(self, path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        self.snapshots = data["snapshots"]
        self.cases = data["cases"]

    def search(self, case: Case, config: Config) -> tuple[SearchResult, float]:
        row = self.cases[case.case_id]
        return SearchResult.model_validate(row["search"]), row["search_ms"]

    def answer(self, case: Case, config: Config) -> tuple[Answer, float]:
        row = self.cases[case.case_id]
        return Answer.model_validate(row["answer"]), row["answer_ms"]

    def citation(self, answer_id: str, citation_id: str) -> CitationDetail:
        return CitationDetail.model_validate(
            self.cases_by_answer(answer_id)["citations"][citation_id]
        )

    def cases_by_answer(self, answer_id: str) -> dict[str, Any]:
        return next(
            item for item in self.cases.values() if item["answer"]["answer_id"] == answer_id
        )

    def snapshot(self, version_id: str) -> Snapshot:
        return Snapshot.model_validate(self.snapshots[version_id])

    def profile_revision(self, profile_id: str) -> str | None:
        return None

    def service_identity(self) -> dict[str, Any]:
        """A recording cannot report a live service; provenance stays synthetic."""
        return {"identity": {}, "retrieval_config": None}


def _recall_failure(mode: str) -> FailureCategory:
    """Name the stage that could actually have lost the evidence for this mode."""
    return {
        "keyword": FailureCategory.KEYWORD_RECALL,
        "vector": FailureCategory.VECTOR_RECALL,
        "fusion": FailureCategory.FUSION,
        "fusion_rerank": FailureCategory.RERANK,
    }.get(mode, FailureCategory.NONE)


def _pinned(targets: list[Any], expected: dict[str, str], candidate_kbs: list[str]) -> bool:
    return len({t.kb_id for t in targets}) == len(targets) and all(
        t.kb_id in candidate_kbs and expected.get(t.kb_id) == t.version_id for t in targets
    )


def _observe(
    case: Case,
    config: Config,
    adapter: Adapter,
    qrels: list[Qrel],
    pinned_snapshots: dict[str, Snapshot] | None = None,
    *,
    live: bool = False,
    expected_profile_revision: str | None = None,
    receipt_sink: list[Any] | None = None,
) -> Observation:
    search, search_ms = adapter.search(case, config)
    if receipt_sink is not None and search.retrieval_receipt is not None:
        receipt_sink.append(search.retrieval_receipt)
    selected = search.selection_result.targets
    predicted = [t.kb_id for t in selected]
    if search.selection_result.status == SelectionStatus.RESOLVED:
        if not selected or not _pinned(selected, config.published_versions, case.candidate_kbs):
            return Observation(
                case,
                predicted,
                search.selection_result.status.value,
                [],
                failure=FailureCategory.AUTHORIZATION,
                notes="unapproved selection scope",
            )
        if search.resolved_scope is None or search.resolved_scope.targets != selected:
            return Observation(
                case,
                predicted,
                search.selection_result.status.value,
                [],
                failure=FailureCategory.AUTHORIZATION,
                notes="resolved selection omitted or changed pinned scope",
            )
    elif selected or search.resolved_scope is not None:
        return Observation(
            case,
            predicted,
            search.selection_result.status.value,
            [],
            failure=FailureCategory.AUTHORIZATION,
            notes="unresolved selection includes targets or a pinned scope",
        )
    hits = search.hits
    if any(hit.version_id != config.published_versions.get(hit.kb_id) for hit in hits):
        return Observation(
            case,
            predicted,
            search.selection_result.status.value,
            [],
            failure=FailureCategory.AUTHORIZATION,
            notes="hit version differs from the configured published snapshot",
        )
    if search.selection_result.status.value != "resolved" and hits:
        return Observation(
            case,
            predicted,
            search.selection_result.status.value,
            [],
            failure=FailureCategory.AUTHORIZATION,
            notes="hits with unresolved selection",
        )
    evidence = [
        RetrievedEvidence(
            kb_id=h.kb_id,
            version_id=h.version_id,
            revision_id=h.revision_id,
            chunk_id=h.chunk_id,
            locator=h.locator.model_dump_json() if h.locator else None,
            score=h.score,
        )
        for h in hits
    ]
    if any(
        (h.kb_id, h.version_id) not in {(t.kb_id, t.version_id) for t in selected} for h in hits
    ) or len({(h.kb_id, h.version_id, h.revision_id, h.chunk_id) for h in hits}) != len(hits):
        return Observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.AUTHORIZATION,
            notes="hit escaped scope or duplicated",
        )
    if (
        live
        and pinned_snapshots is not None
        and any(
            h.kb_id not in pinned_snapshots
            or h.revision_id not in pinned_snapshots[h.kb_id].document_revisions.values()
            for h in hits
        )
    ):
        return Observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.CITATION,
            notes="retrieved revision is not part of the pinned snapshot",
        )
    answer, answer_ms = adapter.answer(case, config)
    if receipt_sink is not None and answer.retrieval_receipt is not None:
        receipt_sink.append(answer.retrieval_receipt)
    answer_mode = answer.answer_mode
    quality_refused = answer.status == AnswerTerminal.REFUSED or answer_mode in {
        "source_only", "refused",
    }

    source_rows: tuple[RetrievedEvidence, ...] = ()
    source_validity: list[bool] = []

    def answer_observation(*args: Any, **kwargs: Any) -> Observation:
        kwargs.setdefault("answer_mode", answer_mode)
        kwargs.setdefault("answer_status", answer.status.value)
        kwargs.setdefault("refused", quality_refused)
        kwargs.setdefault("source_evidence", source_rows)
        kwargs.setdefault("source_valid", tuple(source_validity))
        return Observation(*args, **kwargs)

    if answer.question != case.question:
        return answer_observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.RUNTIME,
            notes="answer question mismatch",
        )
    if (
        answer.status == AnswerTerminal.COMPLETED
        and not answer.text.strip()
        and answer_mode != "source_only"
    ):
        return answer_observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.GENERATION,
            notes="completed answer has empty text",
        )
    if answer.status == AnswerTerminal.COMPLETED and answer.resolved_scope is None:
        return answer_observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.AUTHORIZATION,
            notes="completed answer omitted pinned scope",
        )
    if answer.resolved_scope is not None and (
        not _pinned(answer.resolved_scope.targets, config.published_versions, case.candidate_kbs)
        or (search.resolved_scope is not None and answer.resolved_scope.targets != selected)
    ):
        return answer_observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.AUTHORIZATION,
            notes="answer scope differs from observed pinned selection",
        )
    source_rows = tuple(
        RetrievedEvidence(
            kb_id=source.citation.kb_id,
            version_id=source.citation.version_id,
            revision_id=source.citation.revision_id,
            chunk_id=source.citation.chunk_id,
            locator=source.citation.locator.model_dump_json() if source.citation.locator else None,
        )
        for source in answer.source_evidence
    )
    if answer.source_evidence:
        source_scope = {
            (target.kb_id, target.version_id)
            for target in (answer.resolved_scope.targets if answer.resolved_scope else [])
        }
        if any(
            (source.citation.kb_id, source.citation.version_id) not in source_scope
            or source.citation.kb_id not in case.candidate_kbs
            or config.published_versions.get(source.citation.kb_id) != source.citation.version_id
            for source in answer.source_evidence
        ):
            return answer_observation(
                case, predicted, search.selection_result.status.value, evidence,
                source_evidence=source_rows,
                failure=FailureCategory.AUTHORIZATION,
                notes="source evidence escaped the authorized pinned answer scope",
            )
        identities = [
            (source.citation.kb_id, source.citation.version_id,
             source.citation.revision_id, source.citation.chunk_id)
            for source in answer.source_evidence
        ]
        if any(len(set(values)) != len(values) for values in (
            identities,
            [source.ref for source in answer.source_evidence],
            [source.evidence_id for source in answer.source_evidence],
            [source.citation.citation_id for source in answer.source_evidence],
        )):
            return answer_observation(
                case, predicted, search.selection_result.status.value, evidence,
                source_evidence=source_rows,
                failure=FailureCategory.CITATION,
                notes="source evidence identities or candidate references duplicated",
            )
        hit_identities = {
            (hit.kb_id, hit.version_id, hit.revision_id, hit.chunk_id): hit for hit in hits
        }
        for source, identity in zip(answer.source_evidence, identities, strict=True):
            citation = source.citation
            source_hit = hit_identities.get(identity)
            ok = (
                bool(citation.quote.strip())
                and citation.locator is not None
                and citation.detail_path
                == f"/v1/answers/{answer.answer_id}/citations/{citation.citation_id}"
                and hashlib.sha256(citation.quote.encode("utf-8")).hexdigest()
                == citation.content_hash.removeprefix("sha256:")
            )
            if source_hit is not None:
                ok = ok and (
                    citation.content_hash == source_hit.content_hash
                    and citation.quote == source_hit.text
                    and citation.locator == source_hit.locator
                )
            if pinned_snapshots is not None:
                snapshot = pinned_snapshots.get(citation.kb_id)
                ok = ok and (
                    snapshot is not None
                    and snapshot.version_id == citation.version_id
                    and citation.revision_id in snapshot.document_revisions.values()
                )
            try:
                detail = adapter.citation(answer.answer_id, citation.citation_id)
                ok = (
                    ok and detail.citation == citation
                    and (not source.kb_name or source.kb_name == detail.kb_name)
                    and (
                        not source.document_title or source.document_title == detail.document_title
                    )
                )
            except (httpx.HTTPError, ValueError, KeyError):
                ok = False
            source_validity.append(ok)
        if not all(source_validity):
            return answer_observation(
                case, predicted, search.selection_result.status.value, evidence,
                source_evidence=source_rows, source_valid=tuple(source_validity),
                failure=FailureCategory.CITATION,
                notes="source evidence detail, hash or pinned revision invalid",
            )
    if answer_mode == "source_only" and (
        answer.status != AnswerTerminal.COMPLETED
        or answer.text != "" or answer.answer_points or not source_rows
    ):
        return answer_observation(
            case, predicted, search.selection_result.status.value, evidence,
            source_evidence=source_rows, source_valid=tuple(source_validity),
            failure=FailureCategory.GENERATION,
            notes="source_only requires verified sources without organized text or points",
        )
    if answer.binding is None:
        # A selection that never resolved is refused before any model call; that
        # is a legitimate terminal, so it must not be reported as a runtime fault.
        answer_selection = answer.selection_result or search.selection_result
        unresolved = answer_selection.status is not SelectionStatus.RESOLVED
        refused_without_model = (
            answer.status == AnswerTerminal.REFUSED
            and unresolved
            and not answer.citations
            and not answer.used_kb_ids
            and not answer.source_evidence
        )
        if not refused_without_model:
            return answer_observation(
                case,
                predicted,
                search.selection_result.status.value,
                evidence,
                failure=FailureCategory.RUNTIME,
                notes="answer omitted immutable inference binding",
            )
        expected_refusal = (
            not case.answerable and answer_selection.status.value == case.expected_selection
        )
        return answer_observation(
            case,
            predicted,
            answer_selection.status.value,
            evidence,
            refused=True,
            latency_ms=answer_ms,
            search_latency_ms=search_ms,
            answer_latency_ms=answer_ms,
            failure=FailureCategory.NONE if expected_refusal else FailureCategory.ROUTING,
            notes=(
                "unresolved selection refused before inference binding"
                if expected_refusal
                else "answerable case refused because selection did not resolve"
            ),
        )
    role_digests = {role.role: role.identity.digest for role in answer.binding.roles}
    required_roles = {ModelRole.GENERATOR} if answer.status == AnswerTerminal.COMPLETED else set()
    if answer.status == AnswerTerminal.COMPLETED:
        required_roles.add(ModelRole.SUPPORT_CHECKER)
    if not required_roles <= {role.role for role in answer.binding.roles}:
        return answer_observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.RUNTIME,
            notes="answer binding omitted a required generation/verification role",
        )
    model_digests = tuple(
        sorted({role.identity.digest for role in answer.binding.roles if role.identity.digest})
    )
    if any(role.location.value != "local" for role in answer.binding.roles):
        return answer_observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.AUTHORIZATION,
            notes="nonlocal inference role in local_only evaluation",
        )
    if any(role.identity.identity_status != "resolved" for role in answer.binding.roles) or (
        required_roles and any(not role_digests[role] for role in required_roles)
    ):
        return answer_observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.RUNTIME,
            notes="answer model identity is unresolved",
        )
    if answer.binding.policy.value != config.policy:
        return answer_observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.AUTHORIZATION,
            notes="answer policy differs from requested local policy",
        )
    if (
        live
        and expected_profile_revision is not None
        and (answer.binding.profile_revision != expected_profile_revision)
    ):
        return answer_observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.RUNTIME,
            notes="answer binding differs from pinned profile revision",
        )
    organized_issue = ""
    if answer_mode in {"organized", "partial"}:
        citations_by_id = {citation.citation_id: citation for citation in answer.citations}
        sources_by_id = {source.citation.citation_id: source for source in answer.source_evidence}
        points = answer.answer_points
        if (
            answer.status != AnswerTerminal.COMPLETED
            or not points or not source_rows
            or "".join(point.text for point in points) != answer.text
            or len({point.point_id for point in points}) != len(points)
        ):
            organized_issue = "organized answer text, verified points or source evidence missing"
        elif any(
            point.status != "verified"
            or not point.citation_ids
            or any(
                ref not in sources_by_id
                or not sources_by_id[ref].selected
                or citations_by_id.get(ref) != sources_by_id[ref].citation
                for ref in point.citation_ids
            )
            for point in points
        ):
            organized_issue = "organized point cites evidence outside the verified selected sources"
    validity: list[bool] = []
    cited_evidence: list[RetrievedEvidence] = []
    qrel_by_identity = {rel.identity: rel for rel in qrels if rel.case_id == case.case_id}
    hit_by_identity = {
        (hit.kb_id, hit.version_id, hit.revision_id, hit.chunk_id): hit for hit in hits
    }
    answer_sources = {source.citation.citation_id: source for source in answer.source_evidence}
    for citation in answer.citations:
        if answer_mode is not None and not any(
            citation.citation_id in point.citation_ids for point in answer.answer_points
        ):
            continue
        identity = (citation.kb_id, citation.version_id, citation.revision_id, citation.chunk_id)
        expected_qrel = qrel_by_identity.get(identity)
        source_hit = hit_by_identity.get(identity)
        expanded_source = answer_sources.get(citation.citation_id)
        anchor_id = expanded_source.expanded_from_chunk_id if expanded_source is not None else None
        anchor = hit_by_identity.get((*identity[:3], anchor_id)) if anchor_id is not None else None
        neighbor_match = (
            expanded_source is not None
            and expanded_source.citation == citation
            and anchor is not None
            and anchor.locator is not None
            and citation.locator is not None
            and anchor.locator.kind == citation.locator.kind == "markdown_lines"
            and bool(anchor.locator.heading) and anchor.locator.heading == citation.locator.heading
            and hashlib.sha256(citation.quote.encode("utf-8")).hexdigest()
            == citation.content_hash.removeprefix("sha256:")
        )
        ok = (
            (citation.kb_id, citation.version_id) in config.published_versions.items()
            and citation.kb_id in case.candidate_kbs
            and bool(citation.locator)
            and citation.detail_path
            == f"/v1/answers/{answer.answer_id}/citations/{citation.citation_id}"
            # A citation outside qrels is an unverifiable claim, not a pass.
            and expected_qrel is not None
            and citation.locator == expected_qrel.locator
            # It must also be a chunk this run retrieved, with the same immutable
            # content identity the retriever reported.
            and ((source_hit is not None and citation.content_hash == source_hit.content_hash)
                 or neighbor_match)
        )
        try:
            detail = adapter.citation(answer.answer_id, citation.citation_id)
            ok = ok and detail.citation == citation
        except (httpx.HTTPError, ValueError, KeyError):
            ok = False
        if live and pinned_snapshots is not None:
            snapshot = pinned_snapshots.get(citation.kb_id)
            ok = (
                ok
                and snapshot is not None
                and citation.revision_id in snapshot.document_revisions.values()
            )
        validity.append(ok)
        cited_evidence.append(
            RetrievedEvidence(
                kb_id=citation.kb_id,
                version_id=citation.version_id,
                revision_id=citation.revision_id,
                chunk_id=citation.chunk_id,
                locator=citation.locator.model_dump_json() if citation.locator else None,
            )
        )
    refs = {r.identity for r in qrels if r.case_id == case.case_id}
    ranked = {(h.kb_id, h.version_id, h.revision_id, h.chunk_id) for h in hits}
    status = search.selection_result.status.value
    failure = FailureCategory.NONE
    notes = ""
    if answer.status in {AnswerTerminal.FAILED, AnswerTerminal.CANCELLED, AnswerTerminal.PENDING}:
        failure, notes = FailureCategory.RUNTIME, "answer incomplete"
    elif not case.answerable and not quality_refused:
        failure, notes = FailureCategory.REFUSAL, "unanswerable case not refused"
    elif organized_issue:
        failure, notes = FailureCategory.SUPPORT, organized_issue
    elif any(not v for v in validity):
        failure, notes = FailureCategory.CITATION, "citation detail/identity/locator invalid"
    elif status != case.expected_selection or (
        case.answerable and not set(case.required_kbs) <= set(predicted)
    ):
        failure, notes = FailureCategory.ROUTING, "routing label or required KB mismatch"
    elif case.answerable and not ranked & refs:
        # Attribute by the mode that was actually run: fusion mixes both channels,
        # so blaming one channel invents a cause the run cannot support.
        failure = _recall_failure(config.mode)
        notes = {
            FailureCategory.KEYWORD_RECALL: "no relevant evidence in top 10 (keyword)",
            FailureCategory.VECTOR_RECALL: "no relevant evidence in top 10 (vector)",
            FailureCategory.FUSION: "no relevant evidence in top 10 (keyword+dense fusion)",
            FailureCategory.RERANK: "no relevant evidence after reranking",
        }[failure]
    elif case.answerable and quality_refused:
        failure, notes = FailureCategory.REFUSAL, (
            "answerable case returned source_only" if answer_mode == "source_only"
            else "answerable case refused"
        )
    elif (
        answer.status == AnswerTerminal.COMPLETED and not quality_refused and not cited_evidence
    ):
        failure, notes = FailureCategory.SUPPORT, "completed answer has no citations"
    elif answer_mode == "partial":
        failure, notes = FailureCategory.SUPPORT, "partial answer does not complete the question"
    result = answer_observation(
        case,
        predicted,
        status,
        evidence,
        answer_digest=_answer_digest(answer.text),
        answer_chars=len(answer.text),
        citation_ids=tuple(c.citation_id for c in answer.citations if any(
            item.chunk_id == c.chunk_id and item.kb_id == c.kb_id for item in cited_evidence
        )),
        refused=quality_refused,
        latency_ms=answer_ms,
        search_latency_ms=search_ms,
        answer_latency_ms=answer_ms,
        citation_valid=tuple(validity),
        failure=failure,
        notes=notes,
        human_reviewed_citations=0,
        model_digests=model_digests,
        profile_revision=answer.binding.profile_revision,
        cited_evidence=tuple(cited_evidence),
        retrieval_receipt=answer.retrieval_receipt or search.retrieval_receipt,
    )
    return result


def evaluate(config: Config, adapter: Adapter, *, live: bool) -> tuple[Any, dict[str, Any]]:
    if live and not isinstance(adapter, HTTPAdapter):
        raise ValueError("live evaluation requires an HTTP adapter, not a fake")
    if not live and isinstance(adapter, HTTPAdapter):
        raise ValueError("HTTP results cannot be marked as a recorded fixture")
    if live and (config.base_url is None or config.corpus_root is None):
        raise ValueError("live evaluation requires an explicit server and authorized corpus root")
    if not live and config.recording is None:
        raise ValueError("recorded evaluation requires a recording")
    manifest = load_manifest(config.manifest)
    cases = load_cases(config.cases)
    qrels = load_qrels(config.qrels)
    validate_labels(cases, manifest, qrels)
    # The pinned version must be the exact version the manifest and qrels label,
    # or every metric would be computed against different bytes without saying so.
    manifest_versions = {(doc.kb_id, doc.version_id) for doc in manifest.documents}
    qrel_versions = {(rel.kb_id, rel.version_id) for rel in qrels}
    pinned = set(config.published_versions.items())
    if pinned - manifest_versions:
        raise ValueError("pinned version is not the version labeled in the manifest")
    if qrel_versions - pinned:
        raise ValueError("qrels label a version that is not pinned")
    if live:
        if config.corpus_root is None:
            raise ValueError("live evaluation requires an authorized corpus root")
        analyze_corpus(manifest, config.corpus_root)
    selected = [case for case in cases if case.split == config.split]
    if not selected:
        raise ValueError("requested split is empty")
    if live and len(selected) > 200 and config.max_cases == 0:
        raise ValueError("live run over 200 cases requires an explicit max_cases budget")
    if config.selection_mode == "oracle" and any(not case.answerable for case in selected):
        raise ValueError("oracle comparison is only defined for answerable cases")
    if live and config.mode not in {"keyword", "fusion"}:
        raise ValueError(
            "live runs certify keyword or fusion only; vector-only and rerank need"
            " separately instrumented adapters"
        )
    if (
        not set(kb for case in selected for kb in case.candidate_kbs)
        <= config.published_versions.keys()
    ):
        raise ValueError("missing pinned version for a candidate KB")
    fingerprints: list[str] = []
    pinned_snapshots: dict[str, Snapshot] = {}
    if live:
        for kb_id, version_id in config.published_versions.items():
            snap = adapter.snapshot(version_id)
            if snap.kb_id != kb_id or snap.state != SnapshotState.PUBLISHED:
                raise ValueError("evaluation needs actual published snapshots")
            # A vector-backed snapshot does not decide which retriever the server
            # actually ran: the corpus and snapshot are one variable, the serving
            # configuration is another. Requiring a keyword-only snapshot here
            # made a single-variable ablation on one pinned version impossible
            # (review E1), so both modes accept either snapshot shape. What the
            # run may *claim* is decided by provenance below, not by this gate.
            if config.mode == "fusion" and snap.vector_index != "present":
                raise ValueError(
                    "fusion mode needs a vector-backed snapshot; a keyword-only"
                    " snapshot cannot serve dense retrieval"
                )
            pinned_snapshots[kb_id] = snap
            if snap.embedding_fingerprint is not None:
                fingerprints.append(snap.embedding_fingerprint.fingerprint())
    else:
        for kb_id, version_id in config.published_versions.items():
            snap = adapter.snapshot(version_id)
            if snap.kb_id != kb_id or snap.state != SnapshotState.PUBLISHED:
                raise ValueError("recording needs a published snapshot identity")
            if snap.vector_index != "absent":
                raise ValueError("keyword recording cannot claim a vector-backed snapshot")
            pinned_snapshots[kb_id] = snap
    expected_profile_revision = (
        adapter.profile_revision(config.profile_id)
        if live and config.profile_id is not None
        else None
    )
    if live and config.profile_id is not None and expected_profile_revision is None:
        raise ValueError("the configured inference profile has no resolvable revision")
    observed = []
    receipts: list[Any] = []
    skipped = []
    started = datetime.now(UTC)
    run_id = new_run_id()
    for index, case in enumerate(selected):
        if config.max_cases and index >= config.max_cases:
            skipped.append(
                SkippedCase(
                    case_id=case.case_id,
                    reason="pre-registered execution budget",
                    blocked_by="budget",
                )
            )
            continue
        try:
            observed.append(
                _observe(
                    case,
                    config,
                    adapter,
                    qrels,
                    pinned_snapshots,
                    live=live,
                    expected_profile_revision=expected_profile_revision,
                    receipt_sink=receipts,
                )
            )
        except (httpx.HTTPError, ValueError, KeyError, RuntimeError) as exc:
            row = Observation(
                case,
                [],
                "error",
                [],
                failure=FailureCategory.RUNTIME,
                notes=f"request failed: {type(exc).__name__}",
            )
            observed.append(row)
    dataset = EvaluationDataset(
        manifest_hash=digest(config.manifest),
        cases_hash=digest(config.cases),
        qrels_hash=digest(config.qrels),
        split=config.split,
        licensed=manifest.license_approved,
        case_count=len(selected),
    )
    summary_scope = EvaluationScope(
        published_versions=config.published_versions,
        embedding_fingerprints=sorted(set(fingerprints)),
        profile_revisions=sorted(
            {row.profile_revision for row in observed if row.profile_revision}
        ),
        model_digests=sorted({digest for row in observed for digest in row.model_digests}),
        policy=config.policy,
        mode=config.mode,
    )
    if live and expected_profile_revision is not None:
        observed_revisions = {row.profile_revision for row in observed if row.profile_revision}
        if observed_revisions and observed_revisions != {expected_profile_revision}:
            raise ValueError("observed answer profile revisions differ from the pinned profile")
    environment = EvaluationEnvironment(
        os=platform.platform(),
        python=platform.python_version(),
        started_at=started,
        finished_at=datetime.now(UTC),
        live=live,
    )
    if config.support_review is not None:
        observed = apply_support_review(
            observed,
            load_support_review(config.support_review),
            dataset_manifest_hash=dataset.manifest_hash,
            dataset_cases_hash=dataset.cases_hash,
            dataset_qrels_hash=dataset.qrels_hash,
        )
    report, extras = build_report(
        config.report_id,
        dataset,
        summary_scope,
        environment,
        observed,
        skipped,
        [r for r in qrels if r.case_id in {c.case_id for c in selected}],
    )
    extras["evaluation_source"] = "live_http" if live else "recorded_fixture_not_quality_evidence"
    probe = getattr(adapter, "service_identity", None)
    service = probe() if callable(probe) else {}
    if not isinstance(service, dict):
        service = {}
    extras["run_provenance"] = build_provenance(
        run_id=run_id,
        source="live_http" if live else "recorded_fixture",
        service_build=service.get("identity") or {},
        retrieval_config=service.get("retrieval_config"),
        pinned_versions=dict(config.published_versions),
        manifest_hash=dataset.manifest_hash,
        cases_hash=dataset.cases_hash,
        qrels_hash=dataset.qrels_hash,
        started_at=started.isoformat(),
        finished_at=environment.finished_at.isoformat() if environment.finished_at else None,
        receipts=receipts,
    ).model_dump(mode="json")
    if live:
        # A refusal decided before any model call has no binding by design; it
        # must not make the whole run look like an unverified model identity.
        inference_cases = [row for row in observed if row.profile_revision is not None]
        if inference_cases:
            extras["model_identity_status"] = (
                "resolved"
                if all(row.model_digests for row in inference_cases)
                else "unresolved/failed"
            )
        else:
            # No inference happened, so no model claim is being made: the run is
            # a selection/refusal evaluation and must still be writable.
            extras["model_identity_status"] = "not_invoked"
        extras["quality_gate"] = "pending human support review"
    return report, extras


def main() -> None:
    parser = argparse.ArgumentParser(description="P4-A2 offline quality evaluation")
    parser.add_argument("--config", type=Path, help="run configuration; omit with --compare")
    parser.add_argument("--live", action="store_true", help="explicitly authorize local API calls")
    parser.add_argument(
        "--compare",
        type=Path,
        nargs="+",
        metavar="REPORT",
        help="compare saved report.json files as one-variable retrieval ablations",
    )
    args = parser.parse_args()
    if args.compare:
        from qa_contracts.evaluation import read_report_payload

        reports = [
            read_report_payload(json.loads(path.read_text(encoding="utf-8")))
            for path in args.compare
        ]
        sidecars = [path.with_name("provenance.json") for path in args.compare]
        missing = [str(path) for path in sidecars if not path.is_file()]
        if missing:
            parser.error(
                "ablation requires a provenance.json sidecar for every report: "
                + ", ".join(missing)
            )
        provenances = [
            RunProvenance.model_validate_json(path.read_text(encoding="utf-8")) for path in sidecars
        ]
        print(
            json.dumps(
                compare_ablations(reports, provenances=provenances),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if args.config is None:
        parser.error("--config is required unless --compare is used")
    config = Config.model_validate_json(args.config.read_text(encoding="utf-8"))
    if args.live != (config.base_url is not None):
        parser.error("--live required exactly for base_url runs; recordings cannot be live")
    adapter = (
        HTTPAdapter(config, os.environ.get("QA_EVALUATION_BEARER", ""))
        if args.live
        else RecordedAdapter(config.recording)
    )
    try:
        report, extras = evaluate(config, adapter, live=args.live)
        paths = write_report(report, extras, config.outdir)
        print(json.dumps({"json": str(paths[0]), "markdown": str(paths[1]), "live": args.live}))
    finally:
        if isinstance(adapter, HTTPAdapter):
            adapter.close()


if __name__ == "__main__":
    main()
