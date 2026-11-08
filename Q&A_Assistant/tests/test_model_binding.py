from __future__ import annotations

import pytest

from qa_assistant.model_binding import InferenceBindingValidator
from qa_contracts.errors import InferencePolicyViolation, ModelCapabilityMissing, ModelChanged
from qa_contracts.models import (
    CandidateEmbedder,
    EmbeddingProfile,
    InferenceBinding,
    InferencePolicy,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)


def _identity(*, status: str = "resolved", digest: str | None = "sha256:" + "a" * 64):
    return ModelIdentity(
        model_id="model",
        exact_tag="model:1",
        identity_status=status,
        digest=digest,
        runtime_target_id="runtime",
    )


def _role(role: ModelRole, *, policy=InferencePolicy.LOCAL_ONLY, location="local"):
    return RoleBinding(
        role=role,
        policy=policy,
        identity=_identity(),
        location=location,
        runtime_target_id="runtime",
    )


def test_binding_validates_resolved_identity_and_returns_exact_role() -> None:
    binding = InferenceBinding(
        binding_id="binding-1",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[_role(ModelRole.GENERATOR)],
    )
    validator = InferenceBindingValidator()

    validator.validate(binding)
    assert validator.require_role(binding, ModelRole.GENERATOR) == binding.roles[0]


def test_missing_required_role_fails_closed() -> None:
    binding = InferenceBinding(binding_id="binding-1", policy=InferencePolicy.LOCAL_ONLY)

    with pytest.raises(ModelCapabilityMissing):
        InferenceBindingValidator().require_role(binding, ModelRole.GENERATOR)


def test_unresolved_identity_is_not_usable_for_inference() -> None:
    role = _role(ModelRole.GENERATOR).model_copy(
        update={"identity": _identity(status="unresolved", digest=None)}
    )
    binding = InferenceBinding(
        binding_id="binding-1", policy=InferencePolicy.LOCAL_ONLY, roles=[role]
    )

    with pytest.raises(ModelChanged):
        InferenceBindingValidator().validate(binding)


def test_local_only_rejects_remote_role_at_contract_boundary() -> None:
    with pytest.raises(InferencePolicyViolation):
        _role(ModelRole.GENERATOR, location="configured_remote")


def test_local_only_rejects_remote_candidate_embedder_at_contract_boundary() -> None:
    profile = EmbeddingProfile(
        profile_key="embed-v1",
        model_id="model",
        digest="sha256:" + "a" * 64,
        dimension=3,
        identity=_identity(),
    )
    with pytest.raises(InferencePolicyViolation):
        _role(ModelRole.EMBEDDER, location="configured_remote")

    binding = InferenceBinding(
        binding_id="binding-1",
        policy=InferencePolicy.LOCAL_ONLY,
        candidate_embedders=[
            CandidateEmbedder(
                kb_id="kb",
                version_id="v1",
                fingerprint=profile.fingerprint(),
                binding=_role(ModelRole.EMBEDDER),
            )
        ],
    )
    InferenceBindingValidator().validate(binding)
