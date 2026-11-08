"""Offline recorded or explicitly authorized live HTTP evaluation.

A recorded run proves the evaluator, not model quality. Live runs never install
models, publish versions or obtain credentials from datasets. Search does not
expose a per-request ablation switch: each mode needs a separately configured
and independently recorded adapter; no run is relabelled as another mode.
"""

from __future__ import annotations

import argparse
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
    EvaluationReport,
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
) -> Observation:
    search, search_ms = adapter.search(case, config)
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
    if answer.question != case.question:
        return Observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.RUNTIME,
            notes="answer question mismatch",
        )
    if answer.status == AnswerTerminal.COMPLETED and not answer.text.strip():
        return Observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.GENERATION,
            notes="completed answer has empty text",
        )
    if answer.status == AnswerTerminal.COMPLETED and answer.resolved_scope is None:
        return Observation(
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
        return Observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.AUTHORIZATION,
            notes="answer scope differs from observed pinned selection",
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
        )
        if not refused_without_model:
            return Observation(
                case,
                predicted,
                search.selection_result.status.value,
                evidence,
                refused=answer.status == AnswerTerminal.REFUSED,
                failure=FailureCategory.RUNTIME,
                notes="answer omitted immutable inference binding",
            )
        expected_refusal = (
            not case.answerable and answer_selection.status.value == case.expected_selection
        )
        return Observation(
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
        return Observation(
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
        return Observation(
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
        return Observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.RUNTIME,
            notes="answer model identity is unresolved",
        )
    if answer.binding.policy.value != config.policy:
        return Observation(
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
        return Observation(
            case,
            predicted,
            search.selection_result.status.value,
            evidence,
            failure=FailureCategory.RUNTIME,
            notes="answer binding differs from pinned profile revision",
        )
    validity: list[bool] = []
    cited_evidence: list[RetrievedEvidence] = []
    qrel_by_identity = {rel.identity: rel for rel in qrels if rel.case_id == case.case_id}
    hit_by_identity = {
        (hit.kb_id, hit.version_id, hit.revision_id, hit.chunk_id): hit for hit in hits
    }
    for citation in answer.citations:
        identity = (citation.kb_id, citation.version_id, citation.revision_id, citation.chunk_id)
        expected_qrel = qrel_by_identity.get(identity)
        source_hit = hit_by_identity.get(identity)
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
            and source_hit is not None
            and citation.content_hash == source_hit.content_hash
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
    elif not case.answerable and answer.status != AnswerTerminal.REFUSED:
        failure, notes = FailureCategory.REFUSAL, "unanswerable case not refused"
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
    elif case.answerable and answer.status == AnswerTerminal.REFUSED:
        failure, notes = FailureCategory.REFUSAL, "answerable case refused"
    elif answer.status == AnswerTerminal.COMPLETED and not answer.citations:
        failure, notes = FailureCategory.SUPPORT, "completed answer has no citations"
    result = Observation(
        case,
        predicted,
        status,
        evidence,
        answer_digest=_answer_digest(answer.text),
        answer_chars=len(answer.text),
        citation_ids=tuple(c.citation_id for c in answer.citations),
        refused=answer.status == AnswerTerminal.REFUSED,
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
            if config.mode == "keyword" and snap.vector_index != "absent":
                raise ValueError(
                    "live keyword mode needs a keyword-only snapshot; this server"
                    " fuses dense retrieval, so label it fusion instead"
                )
            if config.mode == "fusion" and snap.vector_index != "present":
                raise ValueError("live fusion mode needs vector-backed published snapshots")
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
    skipped = []
    started = datetime.now(UTC)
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
        observed = apply_support_review(observed, load_support_review(config.support_review))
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
        reports = [
            EvaluationReport.model_validate_json(path.read_text(encoding="utf-8"))
            for path in args.compare
        ]
        print(json.dumps(compare_ablations(reports), ensure_ascii=False, indent=2))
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
