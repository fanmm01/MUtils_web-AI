"""Explicit, verified handoff of one complete candidate retrieval to answer/search."""

from __future__ import annotations

from dataclasses import dataclass

from qa_contracts.answers import Hit
from qa_contracts.errors import PermissionDenied
from qa_contracts.selection import ResolvedScope


@dataclass(frozen=True, slots=True)
class SelectedRetrieval:
    """Hits retrieved once for a pinned selection, bound to their exact call identity."""

    question: str
    scope: ResolvedScope
    binding_id: str
    hits: tuple[Hit, ...]

    def validate_for(
        self,
        question: str,
        scope: ResolvedScope,
        binding_id: str,
        allowed_kb_ids: list[str],
    ) -> None:
        if question != self.question:
            raise ValueError("selected retrieval belongs to a different question")
        if (
            scope.scope_id != self.scope.scope_id
            or scope.targets != self.scope.targets
            or scope.policy_version != self.scope.policy_version
        ):
            raise ValueError("selected retrieval belongs to a different resolved scope")
        if binding_id != self.binding_id:
            raise ValueError("selected retrieval belongs to a different inference binding")
        allowed = set(allowed_kb_ids)
        targets = {(target.kb_id, target.version_id) for target in self.scope.targets}
        seen: set[tuple[str, str, str]] = set()
        for hit in self.hits:
            if (hit.kb_id, hit.version_id) not in targets:
                raise ValueError("selected retrieval contains evidence outside the pinned scope")
            if hit.kb_id not in allowed:
                raise PermissionDenied("read selected retrieval evidence")
            key = (hit.kb_id, hit.version_id, hit.chunk_id)
            if key in seen:
                raise ValueError("selected retrieval contains duplicate evidence chunks")
            seen.add(key)
