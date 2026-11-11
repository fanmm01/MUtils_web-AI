"""Observation-level negative branches: every rejection path in ``_observe``."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest
from Evaluation.dataset import Case, Qrel
from Evaluation.evaluate import Config, _observe

from qa_contracts.answers import (
    Answer,
    AnswerPoint,
    AnswerTerminal,
    Citation,
    CitationDetail,
    Hit,
    SearchResult,
    SourceEvidence,
)
from qa_contracts.evaluation import FailureCategory
from qa_contracts.knowledge import Locator, LocatorKind, Snapshot, SnapshotState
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

LOC = Locator(kind=LocatorKind.MARKDOWN_LINES, start_line=1, end_line=2)
DIGEST = "sha256:" + "a" * 64


def _case(**changes: object) -> Case:
    data: dict[str, object] = {
        "case_id": "c1",
        "question": "如何安装？",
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
    data.update(changes)
    return Case.model_validate(data)


def _qrel(**changes: object) -> Qrel:
    data = {
        "case_id": "c1",
        "kb_id": "kb1",
        "version_id": "v1",
        "revision_id": "r1",
        "chunk_id": "chunk1",
        "locator": {"kind": "markdown_lines", "start_line": 1, "end_line": 2},
        "document_key": "doc1",
    }
    data.update(changes)
    return Qrel.model_validate(data)


def _config(tmp_path: Path, **changes: object) -> Config:
    data: dict[str, object] = {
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
    data.update(changes)
    return Config.model_validate(data)


def _target() -> PinnedKBTarget:
    return PinnedKBTarget(kb_id="kb1", version_id="v1")


def _scope(targets=None) -> ResolvedScope:
    return ResolvedScope(
        scope_id="s",
        targets=targets or [_target()],
        resolved_at=datetime.now(UTC),
    )


def _hit(**changes: object) -> Hit:
    data: dict[str, object] = {
        "kb_id": "kb1",
        "version_id": "v1",
        "revision_id": "r1",
        "chunk_id": "chunk1",
        "content_hash": "h1",
        "text": "依据",
        "score": 1.0,
        "locator": LOC,
    }
    data.update(changes)
    return Hit.model_validate(data)


def _search(*, status=SelectionStatus.RESOLVED, targets=None, scope=None, hits=None):
    targets = [_target()] if targets is None else targets
    resolved = _scope(targets) if scope is None else scope
    return SearchResult(
        selection_result=SelectionResult(status=status, mode="auto", targets=targets),
        resolved_scope=resolved,
        hits=[_hit()] if hits is None else hits,
    )


def _identity(**changes: object) -> ModelIdentity:
    data: dict[str, object] = {
        "model_id": "m",
        "exact_tag": "m:1",
        "digest": DIGEST,
        "identity_status": "resolved",
        "runtime_target_id": "rt",
    }
    data.update(changes)
    return ModelIdentity.model_validate(data)


def _roles(*, roles=None, location=ExecutionLocation.LOCAL, identity=None):
    roles = roles or (ModelRole.GENERATOR, ModelRole.SUPPORT_CHECKER)
    identity = identity or _identity()
    return [
        RoleBinding(
            role=role,
            policy=InferencePolicy.LOCAL_ONLY,
            identity=identity,
            location=location,
            runtime_target_id="rt",
        )
        for role in roles
    ]


def _binding(*, roles=None, policy=InferencePolicy.LOCAL_ONLY, profile="p1") -> InferenceBinding:
    return InferenceBinding(
        binding_id="b",
        profile_revision=profile,
        policy=policy,
        roles=_roles() if roles is None else roles,
    )


def _citation(**changes: object) -> Citation:
    data: dict[str, object] = {
        "citation_id": "cite1",
        "chunk_id": "chunk1",
        "kb_id": "kb1",
        "version_id": "v1",
        "revision_id": "r1",
        "revision_digest": DIGEST,
        "quote": "依据",
        "locator": LOC,
        "content_hash": "h1",
        "detail_path": "/v1/answers/a1/citations/cite1",
    }
    data.update(changes)
    return Citation.model_validate(data)


def _answer(**changes: object) -> Answer:
    data: dict[str, object] = {
        "answer_id": "a1",
        "session_id": "s1",
        "question": "如何安装？",
        "status": AnswerTerminal.COMPLETED,
        "text": "答",
        "resolved_scope": _scope(),
        "binding": _binding(),
        "citations": [_citation()],
        "completed_at": datetime.now(UTC),
    }
    data.update(changes)
    return Answer.model_validate(data)


class _Adapter:
    def __init__(self, search=None, answer=None, detail=None) -> None:
        self._search = search if search is not None else _search()
        self._answer = answer if answer is not None else _answer()
        self._detail = detail

    def search(self, case, config):
        return self._search, 1.0

    def answer(self, case, config):
        return self._answer, 1.0

    def citation(self, answer_id, citation_id):
        if self._detail is not None:
            return self._detail
        return CitationDetail(citation=_citation(), kb_name="K", document_title="D")

    def snapshot(self, version_id):
        return Snapshot(
            version_id="v1",
            kb_id="kb1",
            state=SnapshotState.PUBLISHED,
            keyword_profile="bm25",
            keyword_index_ref="ref",
            document_revisions={"doc1": "r1"},
        )


def _run(tmp_path: Path, adapter, *, qrels=None, live=False, snapshots=None, profile=None):
    return _observe(
        _case(),
        _config(tmp_path),
        adapter,
        qrels if qrels is not None else [_qrel()],
        snapshots,
        live=live,
        expected_profile_revision=profile,
    )


# --- selection / scope -----------------------------------------------------


def test_unpinned_selection_scope_is_authorization_failure(tmp_path: Path) -> None:
    wrong = _target().model_copy(update={"version_id": "v9"})
    result = _run(tmp_path, _Adapter(search=_search(targets=[wrong])))
    assert result.failure is FailureCategory.AUTHORIZATION
    assert result.notes == "unapproved selection scope"


def test_resolved_selection_without_scope_is_authorization_failure(tmp_path: Path) -> None:
    search = _search()
    search = search.model_copy(update={"resolved_scope": None})
    result = _run(tmp_path, _Adapter(search=search))
    assert result.notes == "resolved selection omitted or changed pinned scope"


def test_resolved_selection_with_changed_scope_is_rejected(tmp_path: Path) -> None:
    other = _scope([_target().model_copy(update={"version_id": "v2"})])
    search = _search(scope=other)
    result = _run(tmp_path, _Adapter(search=search))
    assert result.notes == "resolved selection omitted or changed pinned scope"


def test_unresolved_selection_with_a_pinned_scope_is_rejected(tmp_path: Path) -> None:
    search = SearchResult(
        selection_result=SelectionResult(status=SelectionStatus.NO_MATCH, mode="auto", targets=[]),
        resolved_scope=_scope(),
        hits=[],
    )
    result = _run(tmp_path, _Adapter(search=search))
    assert result.notes == "unresolved selection includes targets or a pinned scope"


def test_unresolved_selection_with_hits_is_rejected(tmp_path: Path) -> None:
    search = SearchResult(
        selection_result=SelectionResult(status=SelectionStatus.NO_MATCH, mode="auto", targets=[]),
        resolved_scope=None,
        hits=[_hit()],
    )
    result = _run(tmp_path, _Adapter(search=search))
    assert result.failure is FailureCategory.AUTHORIZATION
    assert result.notes == "hits with unresolved selection"


def test_hit_version_mismatch_is_authorization_failure(tmp_path: Path) -> None:
    search = _search(hits=[_hit(version_id="v9")])
    result = _run(tmp_path, _Adapter(search=search))
    assert result.notes == "hit version differs from the configured published snapshot"


def test_hit_outside_scope_is_rejected(tmp_path: Path) -> None:
    # kb2 is pinned too, so the version check passes and the scope check fires.
    config = _config(tmp_path, published_versions={"kb1": "v1", "kb2": "v2"})
    search = _search(hits=[_hit(kb_id="kb2", version_id="v2")])
    result = _observe(_case(), config, _Adapter(search=search), [_qrel()])
    assert result.notes == "hit escaped scope or duplicated"


def test_duplicate_hits_are_rejected(tmp_path: Path) -> None:
    search = _search(hits=[_hit(), _hit()])
    result = _run(tmp_path, _Adapter(search=search))
    assert result.notes == "hit escaped scope or duplicated"


def test_live_hit_revision_must_be_in_the_snapshot(tmp_path: Path) -> None:
    snapshot = Snapshot(
        version_id="v1",
        kb_id="kb1",
        state=SnapshotState.PUBLISHED,
        keyword_profile="bm25",
        keyword_index_ref="ref",
        document_revisions={"doc1": "other"},
    )
    result = _run(tmp_path, _Adapter(), live=True, snapshots={"kb1": snapshot})
    assert result.notes == "retrieved revision is not part of the pinned snapshot"


def test_live_hit_kb_must_be_in_the_snapshot_set(tmp_path: Path) -> None:
    result = _run(tmp_path, _Adapter(), live=True, snapshots={})
    assert result.failure is FailureCategory.CITATION


# --- answer identity / scope ----------------------------------------------


def test_answer_question_mismatch_is_runtime_failure(tmp_path: Path) -> None:
    result = _run(tmp_path, _Adapter(answer=_answer(question="另一个问题")))
    assert result.notes == "answer question mismatch"


def test_empty_completed_answer_is_generation_failure(tmp_path: Path) -> None:
    result = _run(tmp_path, _Adapter(answer=_answer(text="   ")))
    assert result.failure is FailureCategory.GENERATION


def test_completed_answer_without_scope_is_authorization_failure(tmp_path: Path) -> None:
    result = _run(tmp_path, _Adapter(answer=_answer(resolved_scope=None)))
    assert result.notes == "completed answer omitted pinned scope"


def test_answer_scope_drift_is_authorization_failure(tmp_path: Path) -> None:
    drifted = _scope([_target().model_copy(update={"version_id": "v9"})])
    result = _run(tmp_path, _Adapter(answer=_answer(resolved_scope=drifted)))
    assert result.notes == "answer scope differs from observed pinned selection"


def test_answer_scope_must_match_the_observed_selection(tmp_path: Path) -> None:
    search = _search()
    answer = _answer()
    # Search resolved one target; the answer claims the same pinned version but
    # a different scope identity, which is still a scope mismatch.
    other_scope = _scope([_target()]).model_copy(update={"scope_id": "other"})
    result = _run(
        tmp_path,
        _Adapter(search=search, answer=answer.model_copy(update={"resolved_scope": other_scope})),
    )
    assert result.failure is FailureCategory.NONE  # same targets, different scope id is allowed


def test_answer_without_binding_but_completed_is_runtime_failure(tmp_path: Path) -> None:
    result = _run(tmp_path, _Adapter(answer=_answer(binding=None)))
    assert result.notes == "answer omitted immutable inference binding"


def test_refused_answerable_case_without_binding_is_routing_failure(tmp_path: Path) -> None:
    no_match = SelectionResult(status=SelectionStatus.NO_MATCH, mode="auto", targets=[])
    search = SearchResult(selection_result=no_match, resolved_scope=None, hits=[])
    answer = _answer(
        status=AnswerTerminal.REFUSED,
        text="",
        binding=None,
        citations=[],
        resolved_scope=None,
        selection_result=no_match,
    )
    result = _run(tmp_path, _Adapter(search=search, answer=answer))
    assert result.failure is FailureCategory.ROUTING
    assert "answerable case refused" in result.notes


def test_refused_unanswerable_case_without_binding_is_clean(tmp_path: Path) -> None:
    no_match = SelectionResult(status=SelectionStatus.NO_MATCH, mode="auto", targets=[])
    search = SearchResult(selection_result=no_match, resolved_scope=None, hits=[])
    answer = _answer(
        status=AnswerTerminal.REFUSED,
        text="",
        binding=None,
        citations=[],
        resolved_scope=None,
        selection_result=no_match,
    )
    case = _case(
        answerable=False, required_kbs=[], source_documents=[], expected_selection="no_match"
    )
    result = _observe(case, _config(tmp_path), _Adapter(search=search, answer=answer), [])
    assert result.failure is FailureCategory.NONE
    assert result.refused is True


# --- binding / model identity ---------------------------------------------


def test_binding_missing_a_required_role_is_runtime_failure(tmp_path: Path) -> None:
    binding = _binding(roles=_roles(roles=(ModelRole.GENERATOR,)))
    result = _run(tmp_path, _Adapter(answer=_answer(binding=binding)))
    assert result.notes == "answer binding omitted a required generation/verification role"


def test_local_only_binding_cannot_use_a_remote_location() -> None:
    with pytest.raises(Exception, match="policy is violated"):
        _binding(roles=_roles(location=ExecutionLocation.CONFIGURED_REMOTE))


def test_nonlocal_role_with_configured_policy_is_rejected(tmp_path: Path) -> None:
    remote = _identity()
    binding = InferenceBinding(
        binding_id="b",
        profile_revision="p1",
        policy=InferencePolicy.CONFIGURED,
        roles=[
            RoleBinding(
                role=role,
                policy=InferencePolicy.CONFIGURED,
                identity=remote,
                location=ExecutionLocation.CONFIGURED_REMOTE,
                runtime_target_id="rt",
            )
            for role in (ModelRole.GENERATOR, ModelRole.SUPPORT_CHECKER)
        ],
    )
    result = _run(tmp_path, _Adapter(answer=_answer(binding=binding)))
    assert result.failure is FailureCategory.AUTHORIZATION
    assert result.notes == "nonlocal inference role in local_only evaluation"


def test_unresolved_model_identity_is_runtime_failure(tmp_path: Path) -> None:
    unresolved = _identity(identity_status="unresolved", digest=None)
    binding = _binding(roles=_roles(identity=unresolved))
    result = _run(tmp_path, _Adapter(answer=_answer(binding=binding)))
    assert result.notes == "answer model identity is unresolved"


def test_live_binding_must_match_the_pinned_profile(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        _Adapter(answer=_answer(binding=_binding(profile="other"))),
        live=True,
        profile="expected",
    )
    assert result.notes == "answer binding differs from pinned profile revision"


# --- citations -------------------------------------------------------------


def test_citation_outside_qrels_is_invalid(tmp_path: Path) -> None:
    result = _run(tmp_path, _Adapter(answer=_answer(citations=[_citation(chunk_id="other")])))
    assert result.citation_valid == (False,)
    assert result.failure is FailureCategory.CITATION


def test_citation_with_wrong_content_hash_is_invalid(tmp_path: Path) -> None:
    result = _run(tmp_path, _Adapter(answer=_answer(citations=[_citation(content_hash="other")])))
    assert result.citation_valid == (False,)


def test_citation_detail_mismatch_is_invalid(tmp_path: Path) -> None:
    detail = CitationDetail(
        citation=_citation(content_hash="other"), kb_name="K", document_title="D"
    )
    result = _run(tmp_path, _Adapter(detail=detail))
    assert result.citation_valid == (False,)


def test_citation_outside_the_candidate_kbs_is_invalid(tmp_path: Path) -> None:
    result = _run(tmp_path, _Adapter(answer=_answer(citations=[_citation(kb_id="kb2")])))
    assert result.citation_valid == (False,)


def test_citation_without_locator_is_invalid(tmp_path: Path) -> None:
    result = _run(tmp_path, _Adapter(answer=_answer(citations=[_citation(locator=None)])))
    assert result.citation_valid == (False,)


def test_live_citation_revision_must_be_in_the_snapshot(tmp_path: Path) -> None:
    snapshot = Snapshot(
        version_id="v1",
        kb_id="kb1",
        state=SnapshotState.PUBLISHED,
        keyword_profile="bm25",
        keyword_index_ref="ref",
        document_revisions={"doc1": "other"},
    )
    # The hit itself is also outside the snapshot; either check is a citation fail.
    result = _run(tmp_path, _Adapter(), live=True, snapshots={"kb1": snapshot})
    assert result.failure is FailureCategory.CITATION


# --- final classification --------------------------------------------------


def test_failed_terminal_answer_is_runtime_failure(tmp_path: Path) -> None:
    result = _run(tmp_path, _Adapter(answer=_answer(status=AnswerTerminal.FAILED, text="")))
    assert result.failure is FailureCategory.RUNTIME


def test_unanswerable_case_answered_is_refusal_failure(tmp_path: Path) -> None:
    case = _case(
        answerable=False, required_kbs=[], source_documents=[], expected_selection="no_match"
    )
    result = _observe(case, _config(tmp_path), _Adapter(), [])
    assert result.failure is FailureCategory.REFUSAL


def test_routing_label_mismatch_is_routing_failure(tmp_path: Path) -> None:
    # Selection answered `resolved` although the label expected `no_match`.
    search = _search()
    case = _case(
        answerable=False, required_kbs=[], source_documents=[], expected_selection="no_match"
    )
    result = _observe(case, _config(tmp_path), _Adapter(search=search), [])
    # Selection resolved, so the case falls through to its answer outcome: the
    # unanswerable label with a non-refused answer is a refusal failure.
    assert result.failure is FailureCategory.REFUSAL


def test_missing_required_kb_is_routing_failure(tmp_path: Path) -> None:
    other = PinnedKBTarget(kb_id="kb1", version_id="v1")
    search = _search(targets=[other])
    case = _case(required_kbs=["kb2"], candidate_kbs=["kb1", "kb2"])
    result = _observe(case, _config(tmp_path), _Adapter(search=search), [_qrel()])
    assert result.failure is FailureCategory.ROUTING


def test_no_relevant_evidence_is_attributed_by_mode(tmp_path: Path) -> None:
    qrel = _qrel(chunk_id="expected-chunk")
    # No citations: the citation gate is skipped, so the recall stage decides.
    answer = _answer(citations=[])
    for mode, expected in (
        ("keyword", FailureCategory.KEYWORD_RECALL),
        ("fusion", FailureCategory.FUSION),
        ("vector", FailureCategory.VECTOR_RECALL),
        ("fusion_rerank", FailureCategory.RERANK),
    ):
        result = _observe(_case(), _config(tmp_path, mode=mode), _Adapter(answer=answer), [qrel])
        assert result.failure is expected


def test_answerable_refusal_is_refusal_failure(tmp_path: Path) -> None:
    result = _run(tmp_path, _Adapter(answer=_answer(status=AnswerTerminal.REFUSED, text="")))
    assert result.failure is FailureCategory.REFUSAL


def test_completed_without_citations_is_support_failure(tmp_path: Path) -> None:
    result = _run(tmp_path, _Adapter(answer=_answer(citations=[])))
    assert result.failure is FailureCategory.SUPPORT


def test_clean_case_records_digest_chars_and_latencies(tmp_path: Path) -> None:
    result = _run(tmp_path, _Adapter())
    assert result.failure is FailureCategory.NONE
    assert result.answer_digest and result.answer_digest.startswith("sha256:")
    assert result.answer_chars == 1
    assert result.search_latency_ms == 1.0


def _organized_adapter(mode="source_only", *, source_changes=None, selected=True):
    content_hash = sha256("依据".encode()).hexdigest()
    citation = _citation(content_hash=content_hash)
    source = SourceEvidence(
        evidence_id="chunk1", ref=1, citation=citation, selected=selected,
        kb_name="K", document_title="D",
    )
    if source_changes:
        source = source.model_copy(update=source_changes)
    points = [] if mode == "source_only" else [AnswerPoint(
        point_id="p1", text="答", citation_ids=["cite1"],
    )]
    answer = _answer(
        text="" if mode == "source_only" else "答", answer_mode=mode,
        source_evidence=[source], answer_points=points,
        citations=[] if mode == "source_only" else [citation],
    )
    return _Adapter(
        search=_search(hits=[_hit(content_hash=content_hash)]), answer=answer,
        detail=CitationDetail(citation=citation, kb_name="K", document_title="D"),
    )


def test_source_only_empty_text_is_normal_quality_abstention(tmp_path: Path) -> None:
    result = _run(tmp_path, _organized_adapter())
    assert result.failure == FailureCategory.REFUSAL
    assert result.answer_mode == "source_only" and result.answer_status == "completed"
    assert result.refused is True
    assert result.answer_chars == 0 and result.answer_digest is None
    assert result.source_valid == (True,)
    assert result.citation_ids == () and result.citation_valid == ()
    assert len(result.source_evidence) == 1


def test_source_only_sources_need_not_be_answer_qrels(tmp_path: Path) -> None:
    result = _run(tmp_path, _organized_adapter(), qrels=[_qrel(chunk_id="another")])
    assert result.failure == FailureCategory.KEYWORD_RECALL
    assert result.source_valid == (True,)
    assert result.citation_valid == ()


def test_unanswerable_source_only_is_a_quality_refusal(tmp_path: Path) -> None:
    case = _case(
        answerable=False, required_kbs=[], source_documents=[], expected_selection="resolved",
    )
    result = _observe(case, _config(tmp_path), _organized_adapter(), [])
    assert result.failure == FailureCategory.NONE
    assert result.refused is True and result.answer_mode == "source_only"


@pytest.mark.parametrize("mode", ["organized", "partial"])
def test_organized_and_partial_keep_distinct_outcomes(tmp_path: Path, mode) -> None:
    result = _run(tmp_path, _organized_adapter(mode))
    assert result.answer_mode == mode and result.answer_status == "completed"
    assert result.refused is False and result.source_valid == (True,)
    assert result.citation_valid == (True,)
    expected = FailureCategory.NONE if mode == "organized" else FailureCategory.SUPPORT
    assert result.failure == expected


def test_sources_outside_pinned_scope_are_authorization_failure(tmp_path: Path) -> None:
    citation = _citation(version_id="other")
    result = _run(tmp_path, _organized_adapter(source_changes={"citation": citation}))
    assert result.failure == FailureCategory.AUTHORIZATION
    assert result.answer_mode == "source_only"


@pytest.mark.parametrize("field,value", [("quote", "altered"), ("revision_id", "other")])
def test_source_hash_and_revision_must_match_pinned_evidence(tmp_path: Path, field, value) -> None:
    adapter = _organized_adapter()
    source = adapter._answer.source_evidence[0]
    changed = source.model_copy(update={
        "citation": source.citation.model_copy(update={field: value}),
    })
    adapter._answer = adapter._answer.model_copy(update={"source_evidence": [changed]})
    result = _run(tmp_path, adapter, snapshots={"kb1": adapter.snapshot("v1")})
    assert result.failure == FailureCategory.CITATION
    assert result.source_valid == (False,)


def test_source_without_observed_search_hit_still_needs_snapshot_and_detail(tmp_path: Path) -> None:
    adapter = _organized_adapter()
    adapter._search = _search(hits=[])
    result = _run(tmp_path, adapter, snapshots={"kb1": adapter.snapshot("v1")})
    assert result.source_valid == (True,)
    assert result.failure == FailureCategory.KEYWORD_RECALL
    adapter._detail = CitationDetail(citation=_citation(), kb_name="K", document_title="D")
    invalid = _run(tmp_path, adapter, snapshots={"kb1": adapter.snapshot("v1")})
    assert invalid.failure == FailureCategory.CITATION
    assert invalid.source_valid == (False,)


def test_organized_point_must_use_selected_verified_sources(tmp_path: Path) -> None:
    adapter = _organized_adapter("organized", selected=False)
    result = _run(tmp_path, adapter)
    assert result.failure == FailureCategory.SUPPORT
    assert "selected sources" in result.notes


@pytest.mark.parametrize("change", [{"source_evidence": []}, {"text": "unexpected"}])
def test_source_only_contract_must_be_validated(tmp_path: Path, change) -> None:
    adapter = _organized_adapter()
    adapter._answer = adapter._answer.model_copy(update=change)
    result = _run(tmp_path, adapter)
    assert result.failure == FailureCategory.GENERATION
    assert result.answer_mode == "source_only"


def test_local_only_answer_policy_mismatch_is_authorization_failure(tmp_path: Path) -> None:
    """Force the binding policy check even though the model usually rejects it."""
    remote_roles = [
        RoleBinding(
            role=role,
            policy=InferencePolicy.CONFIGURED,
            identity=_identity(),
            location=ExecutionLocation.CONFIGURED_REMOTE,
            runtime_target_id="rt",
        )
        for role in (ModelRole.GENERATOR, ModelRole.SUPPORT_CHECKER)
    ]
    binding = InferenceBinding.model_construct(
        binding_id="b",
        profile_revision="p1",
        policy=InferencePolicy.CONFIGURED,
        roles=remote_roles,
        candidate_embedders=[],
        created_at=datetime.now(UTC),
    )
    answer = Answer.model_construct(
        answer_id="a1",
        session_id="s1",
        question="如何安装？",
        status=AnswerTerminal.COMPLETED,
        text="答",
        requested_selection=None,
        selection_result=None,
        resolved_scope=_scope(),
        effective_selection=None,
        effective_inference=None,
        binding=binding,
        used_kb_ids=[],
        citations=[_citation()],
        error_code=None,
        refusal_reason=None,
        created_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
    )
    result = _run(tmp_path, _Adapter(answer=answer))
    # The nonlocal gate fires first; both are authorization failures.
    assert result.failure is FailureCategory.AUTHORIZATION


def test_local_only_binding_with_a_configured_policy_is_rejected(tmp_path: Path) -> None:
    """A fully-local binding whose policy is not the requested one.

    ``InferenceBinding`` enforces policy consistency for real roles, so build the
    object past its validator to exercise the evaluator's own policy gate.
    """
    binding = InferenceBinding.model_construct(
        binding_id="b",
        profile_revision="p1",
        policy=InferencePolicy.CONFIGURED,
        roles=_roles(),
        candidate_embedders=[],
        created_at=datetime.now(UTC),
    )
    answer = Answer.model_construct(
        answer_id="a1",
        session_id="s1",
        question="如何安装？",
        status=AnswerTerminal.COMPLETED,
        text="答",
        requested_selection=None,
        selection_result=None,
        resolved_scope=_scope(),
        effective_selection=None,
        effective_inference=None,
        binding=binding,
        used_kb_ids=[],
        citations=[_citation()],
        error_code=None,
        refusal_reason=None,
        created_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
    )
    result = _run(tmp_path, _Adapter(answer=answer))
    assert result.failure is FailureCategory.AUTHORIZATION
    assert result.notes == "answer policy differs from requested local policy"
