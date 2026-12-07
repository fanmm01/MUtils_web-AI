"""Provider-independent validation for immutable inference bindings."""

from __future__ import annotations

from qa_contracts.errors import (
    InferencePolicyViolation,
    ModelCapabilityMissing,
    ModelChanged,
    ValidationFailed,
)
from qa_contracts.models import (
    ExecutionLocation,
    InferenceBinding,
    InferencePolicy,
    ModelRole,
    RoleBinding,
)


class InferenceBindingValidator:
    """Reject invalid, unresolved, or policy-incompatible model bindings."""

    def validate(self, binding: InferenceBinding) -> None:
        if not isinstance(binding, InferenceBinding):
            raise ValidationFailed()
        if len({item.role for item in binding.roles}) != len(binding.roles):
            raise ValidationFailed()
        role_bindings = [
            *binding.roles,
            *(candidate.binding for candidate in binding.candidate_embedders),
        ]
        for role_binding in role_bindings:
            self.validate_role(role_binding)

    def validate_role(self, role_binding: RoleBinding) -> None:
        if (
            role_binding.policy == InferencePolicy.LOCAL_ONLY
            and role_binding.location.value != "local"
        ):
            raise InferencePolicyViolation(role_binding.role.value)
        remote_alias = role_binding.policy == InferencePolicy.CONFIGURED and (
            (
                role_binding.location == ExecutionLocation.CONFIGURED_REMOTE
                and (
                    role_binding.role in {ModelRole.GENERATOR, ModelRole.REWRITER}
                    or (
                        role_binding.role == ModelRole.EMBEDDER
                        and bool(role_binding.identity.deployment_revision)
                    )
                )
            )
            or (
                role_binding.runtime_target_id is not None
                and role_binding.location == ExecutionLocation.LOCAL
                and role_binding.role in {ModelRole.SUPPORT_CHECKER, ModelRole.TOKEN_COUNTER}
            )
        )
        if role_binding.identity.identity_status != "resolved" and not remote_alias:
            raise ModelChanged("resolved model identity", "unresolved")

    def require_role(self, binding: InferenceBinding, role: ModelRole) -> RoleBinding:
        self.validate(binding)
        try:
            return binding.require_role(role)
        except ModelCapabilityMissing:
            raise
