"""Provider-independent validation for immutable inference bindings."""

from __future__ import annotations

from qa_contracts.errors import (
    InferencePolicyViolation,
    ModelCapabilityMissing,
    ModelChanged,
    ValidationFailed,
)
from qa_contracts.models import InferenceBinding, InferencePolicy, ModelRole, RoleBinding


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
        if role_binding.identity.identity_status != "resolved":
            raise ModelChanged("resolved model identity", "unresolved")

    def require_role(self, binding: InferenceBinding, role: ModelRole) -> RoleBinding:
        self.validate(binding)
        try:
            return binding.require_role(role)
        except ModelCapabilityMissing:
            raise
