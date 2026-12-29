"""Wave 1 blind-review regression tests for Contracts (B-P1-33, B-P1-34, B-P1-35, B-P2-22)."""

from __future__ import annotations

import copy
import json
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from qa_contracts.answers import (
    GenerationRequest,
    PinnedAnswerCall,
    PinnedAnswerContext,
    PinnedRequestContext,
    PinnedSearchCall,
    SearchRequest,
)
from qa_contracts.base import utc_now
from qa_contracts.evaluation import EVALUATION_REPORT_VERSION, read_report_payload
from qa_contracts.knowledge import PutDocument
from qa_contracts.models import (
    AccessScope,
    EffectiveInference,
    ExecutionLocation,
    InferenceBinding,
    InferencePolicy,
    InferenceSelection,
    InstallPreview,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_contracts.selection import (
    AutoSelection,
    EffectiveSelection,
    ExplicitSelection,
    KBTarget,
    PinnedKBTarget,
    ResolvedScope,
)

ROOT = Path(__file__).resolve().parents[2]
REPORT_FIXTURE = ROOT / "Evaluation/fixtures/report.example.json"


def _binding() -> InferenceBinding:
    identity = ModelIdentity(
        model_id="gen",
        exact_tag="gen:1",
        digest="sha256:" + "a" * 64,
        identity_status="resolved",
        runtime_target_id="runtime1",
    )
    return InferenceBinding(
        binding_id="b1",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[
            RoleBinding(
                role=ModelRole.GENERATOR,
                policy=InferencePolicy.LOCAL_ONLY,
                identity=identity,
                runtime_target_id="runtime1",
            )
        ],
    )


def _request_context(
    selection: ExplicitSelection | AutoSelection,
    *,
    source: str = "request",
    kb_ids: list[str] | None = None,
    session_id: str | None = None,
    answer_id: str | None = None,
) -> PinnedRequestContext:
    return PinnedRequestContext(
        session_id=session_id,
        answer_id=answer_id,
        principal_id="p1",
        scope_revision=1,
        inference_revision=1,
        effective_selection=EffectiveSelection(selection=selection, source=source),
        effective_inference=EffectiveInference(
            selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY, profile_id="prof1"),
            profile_revision="prof-rev-1",
            source=source,
        ),
        access=AccessScope(
            principal_id="p1",
            kb_ids=kb_ids or ["kb1", "kb2", "kb3"],
            allowed_policies=[InferencePolicy.LOCAL_ONLY],
            allowed_profile_ids=["prof1"],
        ),
    )


# -- B-P1-33 --------------------------------------------------------------


@pytest.mark.parametrize("source", ["request", "session", "default"])
def test_b_p1_33_explicit_selection_enforced_for_every_source_and_exact_set(
    source: str,
) -> None:
    selection = ExplicitSelection(
        targets=[
            KBTarget(kb_id="kb1", version_id="v1"),
            KBTarget(kb_id="kb2", version_id=None),
        ]
    )
    ctx = _request_context(selection, source=source)

    exact_scope = ResolvedScope(
        scope_id="s-ok",
        targets=[
            PinnedKBTarget(kb_id="kb1", version_id="v1"),
            PinnedKBTarget(kb_id="kb2", version_id="v2"),
        ],
    )
    ctx.assert_scope_authorized(exact_scope)
    PinnedSearchCall(
        request=SearchRequest(question="q", selection=selection),
        context=ctx,
        resolved_scope=exact_scope,
        binding=_binding(),
    )

    # Dropping a requested KB in multi-KB explicit selection must fail.
    dropped_kb = ResolvedScope(
        scope_id="s-drop",
        targets=[PinnedKBTarget(kb_id="kb1", version_id="v1")],
    )
    with pytest.raises(ValueError, match="explicitly requested"):
        ctx.assert_scope_authorized(dropped_kb)
    with pytest.raises(ValidationError):
        PinnedSearchCall(
            request=SearchRequest(question="q", selection=selection),
            context=ctx,
            resolved_scope=dropped_kb,
            binding=_binding(),
        )

    # Extra KB not in explicit targets (even if authorized in access.kb_ids) must fail.
    extra_kb = ResolvedScope(
        scope_id="s-extra",
        targets=[
            PinnedKBTarget(kb_id="kb1", version_id="v1"),
            PinnedKBTarget(kb_id="kb2", version_id="v2"),
            PinnedKBTarget(kb_id="kb3", version_id="v3"),
        ],
    )
    with pytest.raises(ValueError, match="explicitly requested"):
        ctx.assert_scope_authorized(extra_kb)

    # Mismatched pinned version_id must fail even for session/default sources.
    wrong_version = ResolvedScope(
        scope_id="s-ver",
        targets=[
            PinnedKBTarget(kb_id="kb1", version_id="v999"),
            PinnedKBTarget(kb_id="kb2", version_id="v2"),
        ],
    )
    with pytest.raises(ValueError, match="explicitly requested"):
        ctx.assert_scope_authorized(wrong_version)

    # PinnedAnswerCall enforces the same session-sourced explicit selection.
    answer_ctx = _request_context(
        selection, source=source, session_id="sess1", answer_id="ans1"
    )
    with pytest.raises(ValidationError):
        PinnedAnswerCall(
            generation=GenerationRequest(
                generation_id="gen1",
                answer_id="ans1",
                session_id="sess1",
                scope_revision=1,
                inference_revision=1,
                binding_id="b1",
                question="q",
                prompt="prompt",
            ),
            context=PinnedAnswerContext(
                session_id="sess1",
                scope_revision=1,
                inference_revision=1,
                principal_id="p1",
                answer_id="ans1",
                resolved_scope=dropped_kb,
                effective_inference=answer_ctx.effective_inference,
                access=answer_ctx.access,
                current_segment_id="seg1",
            ),
            request=answer_ctx,
            resolved_scope=dropped_kb,
            binding=_binding(),
        )


@pytest.mark.parametrize("source", ["request", "session", "default"])
def test_b_p1_33_auto_selection_enforces_candidate_kb_ids_and_max_kbs(source: str) -> None:
    selection = AutoSelection(candidate_kb_ids=["kb1", "kb2"], max_kbs=1)
    ctx = _request_context(selection, source=source, kb_ids=["kb1", "kb2", "kb3"])

    valid = ResolvedScope(
        scope_id="s-ok",
        targets=[PinnedKBTarget(kb_id="kb1", version_id="v1")],
    )
    ctx.assert_scope_authorized(valid)

    # kb3 is in access.kb_ids, but outside candidate_kb_ids -> rejected.
    outside_candidates = ResolvedScope(
        scope_id="s-cand",
        targets=[PinnedKBTarget(kb_id="kb3", version_id="v3")],
    )
    with pytest.raises(ValueError, match="candidate"):
        ctx.assert_scope_authorized(outside_candidates)

    # Two KBs both inside candidate_kb_ids, but exceeds max_kbs=1 -> rejected.
    exceeds_max = ResolvedScope(
        scope_id="s-max",
        targets=[
            PinnedKBTarget(kb_id="kb1", version_id="v1"),
            PinnedKBTarget(kb_id="kb2", version_id="v2"),
        ],
    )
    with pytest.raises(ValueError, match="max_kbs"):
        ctx.assert_scope_authorized(exceeds_max)
    with pytest.raises(ValidationError):
        PinnedSearchCall(
            request=SearchRequest(question="q", selection=selection),
            context=ctx,
            resolved_scope=exceeds_max,
            binding=_binding(),
        )


# -- B-P1-34 (contract validation) ----------------------------------------


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "../escape.md",
        "a/../b.md",
        "/etc/passwd",
        r"a\b.md",
        "C:drive.md",
        "C:/abs.md",
        "./dot.md",
        "a//b.md",
        "bad\x00name.md",
        "bad\nname.md",
    ],
)
def test_b_p1_34_put_document_rejects_unsafe_relative_path(bad_path: str) -> None:
    with pytest.raises(ValidationError, match="relative paths"):
        PutDocument(kb_id="kb1", title="Doc", text="body", relative_path=bad_path)


def test_b_p1_34_put_document_accepts_none_and_safe_relative_paths() -> None:
    assert PutDocument(kb_id="kb1", title="Doc", text="body").relative_path is None
    doc = PutDocument(kb_id="kb1", title="Doc", text="body", relative_path="notes/guide.md")
    assert doc.relative_path == "notes/guide.md"


# -- B-P1-35 --------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_cache",
    [
        r"C:\Users\admin\.ollama\models",
        r"\\fileserver\share\models",
        r"\models\ollama",
        r"models\sub",
        "C:models",
        "C:/Users/admin/models",
        "/var/cache/ollama",
        "relative/cache",
        "http://127.0.0.1:11434/cache",
        "cache:colon",
    ],
)
@pytest.mark.parametrize("location", [ExecutionLocation.LOCAL, ExecutionLocation.CONFIGURED_REMOTE])
def test_b_p1_35_install_preview_rejects_path_or_url_target_cache(
    bad_cache: str, location: ExecutionLocation
) -> None:
    now = utc_now()
    with pytest.raises(ValidationError, match="server-owned opaque"):
        InstallPreview(
            preview_id="p1",
            target_id="ollama",
            target_location=location,
            model_ref="qwen:latest",
            preview_hash="h1",
            principal_id="admin",
            created_at=now,
            expires_at=now + timedelta(minutes=5),
            target_cache=bad_cache,
        )


def test_b_p1_35_install_preview_allows_opaque_target_cache_label() -> None:
    now = utc_now()
    preview = InstallPreview(
        preview_id="p1",
        target_id="ollama",
        target_location=ExecutionLocation.LOCAL,
        model_ref="qwen:latest",
        preview_hash="h1",
        principal_id="admin",
        created_at=now,
        expires_at=now + timedelta(minutes=5),
        target_cache="ollama-default-cache",
    )
    assert preview.target_cache == "ollama-default-cache"


# -- B-P2-22 --------------------------------------------------------------


def _base_report_payload() -> dict[str, object]:
    return json.loads(REPORT_FIXTURE.read_text(encoding="utf-8"))


def test_b_p2_22_read_report_payload_rejects_v2_answer_text_and_bool_version() -> None:
    v2_with_answer_text = _base_report_payload()
    assert v2_with_answer_text["report_version"] == 2
    v2_with_answer_text["cases"][0]["answer_text"] = "leaked corpus text"  # type: ignore[index]
    with pytest.raises(ValidationError):
        read_report_payload(v2_with_answer_text)

    # Omitting report_version must NOT default to v1 and strip forbidden answer_text.
    missing_version_with_answer = copy.deepcopy(_base_report_payload())
    missing_version_with_answer.pop("report_version")
    missing_version_with_answer["cases"][0]["answer_text"] = "leaked without version"  # type: ignore[index]
    with pytest.raises(ValidationError):
        read_report_payload(missing_version_with_answer)

    # Non-int report_version (including bool, float 2.0, str, None) must be rejected.
    for bad_version in (True, False, 1.0, 2.0, "1", "2", None):
        bad = copy.deepcopy(_base_report_payload())
        bad["report_version"] = bad_version
        with pytest.raises(ValidationError):
            read_report_payload(bad)

    # Genuine integer v1 still strips retired answer_text and upgrades to v2.
    v1 = copy.deepcopy(_base_report_payload())
    v1["report_version"] = 1
    v1["cases"][0]["answer_text"] = "retired v1 prose"  # type: ignore[index]
    upgraded = read_report_payload(v1)
    assert upgraded.report_version == EVALUATION_REPORT_VERSION
    assert "answer_text" not in upgraded.cases[0].model_dump(mode="json")

    # Clean v2 (with or without explicit report_version) still loads normally.
    clean = read_report_payload(_base_report_payload())
    assert clean.report_version == EVALUATION_REPORT_VERSION
    clean_omitted = copy.deepcopy(_base_report_payload())
    clean_omitted.pop("report_version")
    assert read_report_payload(clean_omitted).report_version == EVALUATION_REPORT_VERSION
