"""Deterministic, authorized, model-free P2 knowledge-base selection."""

from __future__ import annotations

import asyncio
import re
import unicodedata
from typing import TYPE_CHECKING
from uuid import uuid4

from qa_contracts.answers import Hit
from qa_contracts.errors import ModelCapabilityMissing, PermissionDenied, ValidationFailed
from qa_contracts.models import InferenceBinding, ModelRole
from qa_contracts.operations import AccessScope
from qa_contracts.selection import (
    AutoSelection,
    CatalogQuery,
    ExplicitSelection,
    KBDescriptor,
    KBTarget,
    PinnedKBTarget,
    PreparedSelection,
    ProbeBudget,
    ProbeResult,
    RankedKB,
    ResolvedScope,
    RetrievalSelection,
    RoutingContext,
    SelectionResult,
    SelectionStatus,
)

if TYPE_CHECKING:
    from qa_contracts.ports import KnowledgeCatalog, Reranker, SnapshotReader

_TERM = re.compile(r"[㐀-鿿]+|[a-z0-9_]+(?:[-./][a-z0-9_]+)*")


class _PinnedChunkReader:
    def __init__(self, snapshots: SnapshotReader, scope: ResolvedScope) -> None:
        if len(scope.targets) != 1:
            raise PermissionDenied("probe pinned knowledge base")
        self._snapshots = snapshots
        self._scope = scope
        self._target = scope.targets[0]

    async def load_chunks(self, chunk_ids, scope, access):
        if scope != self._scope or self._target.kb_id not in access.kb_ids:
            raise PermissionDenied("probe pinned knowledge base")
        return await self._snapshots.load_chunks(self._target, chunk_ids, access)


def _terms(value: str) -> set[str]:
    terms: set[str] = set()
    for match in _TERM.finditer(unicodedata.normalize("NFKC", value).casefold()):
        token = match.group()
        if "㐀" <= token[0] <= "鿿" and len(token) > 1:
            terms.update(token[index : index + 2] for index in range(len(token) - 1))
        else:
            terms.add(token)
    return terms


class KnowledgeRouter:
    """Prepare pins authorized snapshots; selection probes only that captured set."""

    _MAX_PREPARED = 256

    def __init__(
        self,
        *,
        catalog: KnowledgeCatalog,
        snapshots: SnapshotReader,
        retriever: object,
        reranker: Reranker | None = None,
        broaden_candidates: bool = False,
        candidate_kb_cap: int = 50,
    ) -> None:
        if type(candidate_kb_cap) is not int or not 1 <= candidate_kb_cap <= 50:
            raise ValueError("candidate_kb_cap must be between 1 and 50")
        self._broaden_candidates = broaden_candidates
        self._candidate_kb_cap = candidate_kb_cap
        self._catalog = catalog
        self._snapshots = snapshots
        self._retriever = retriever
        self._reranker = reranker
        self._prepared: dict[str, tuple[PreparedSelection, AccessScope, RoutingContext, str]] = {}

    async def prepare(
        self,
        query: str,
        selection: RetrievalSelection,
        context: RoutingContext,
        access: AccessScope,
    ) -> PreparedSelection:
        if not query.strip():
            raise ValidationFailed()
        self._prune_prepared()
        if (
            not isinstance(access, AccessScope)
            or not isinstance(context, RoutingContext)
        ):
            raise ValidationFailed()
        if isinstance(selection, ExplicitSelection):
            requested = selection.targets
            descriptors = await self._catalog.get_authorized(
                access, [target.kb_id for target in requested]
            )
            if [item.kb_id for item in descriptors] != [target.kb_id for target in requested]:
                raise PermissionDenied("retrieve knowledge base")
            pinned = (await self._snapshots.resolve_many(requested, access)).targets
            self._validate_targets(requested, pinned)
            ranked: list[RankedKB] = []
        elif isinstance(selection, AutoSelection):
            if selection.candidate_kb_ids is not None:
                descriptors = await self._catalog.get_authorized(access, selection.candidate_kb_ids)
                if [item.kb_id for item in descriptors] != selection.candidate_kb_ids:
                    raise PermissionDenied("retrieve knowledge base")
            else:
                descriptors = []
                cursor = None
                seen_cursors: set[str] = set()
                while True:
                    page = await self._catalog.list_authorized(
                        access, CatalogQuery(limit=200, cursor=cursor)
                    )
                    descriptors.extend(page.items)
                    if page.next_cursor is None:
                        break
                    if page.next_cursor in seen_cursors:
                        raise ValueError("catalog cursor did not advance")
                    seen_cursors.add(page.next_cursor)
                    cursor = page.next_cursor
            if len({item.kb_id for item in descriptors}) != len(descriptors):
                raise ValueError("catalog returned duplicate knowledge bases")
            if any(item.kb_id not in access.kb_ids or not item.version_id for item in descriptors):
                raise PermissionDenied("retrieve knowledge base")
            ranked = await self.rank_candidates(query, descriptors, context)
            if self._broaden_candidates:
                matched = {item.kb_id: item for item in ranked}
                ranked = [
                    matched.get(item.kb_id) or RankedKB(
                        kb_id=item.kb_id, score=0.0, reason="bounded authorized catalog candidate"
                    )
                    for item in descriptors
                ]
                ranked.sort(key=lambda item: (-item.score, item.kb_id))
                ranked = ranked[: self._candidate_kb_cap]
                selected_ids = {item.kb_id for item in ranked}
                descriptors = sorted(
                    (item for item in descriptors if item.kb_id in selected_ids),
                    key=lambda item: item.kb_id,
                )
            elif not ranked and descriptors:
                # Metadata can be empty even when the authorized immutable
                # snapshot has relevant body evidence. Probe a deterministic,
                # bounded subset; never expand beyond the authorized catalog.
                if len(descriptors) > 50:
                    raise ValueError(
                        "too many authorized fallback candidates; narrow the selection"
                    )
                ranked = [
                    RankedKB(
                        kb_id=item.kb_id, score=0.0, reason="bounded catalog fallback"
                    )
                    for item in sorted(descriptors, key=lambda row: row.kb_id)
                ]
            if len(ranked) > 50:
                # ProbeBudget caps candidate reads; never silently omit likely KBs.
                raise ValueError("too many matching knowledge bases; narrow the candidates")
            ranked_ids = {item.kb_id for item in ranked}
            requested = [
                KBTarget(kb_id=item.kb_id, version_id=item.version_id)
                for item in descriptors if item.kb_id in ranked_ids
            ]
            pinned = (
                (await self._snapshots.resolve_many(requested, access)).targets if requested else []
            )
            self._validate_targets(requested, pinned)
        else:
            raise ValidationFailed()
        prepared = PreparedSelection(
            prepared_id=uuid4().hex,
            requested=selection,
            candidates=descriptors,
            ranked=ranked,
            pinned_targets=pinned,
        )
        self._prepared[prepared.prepared_id] = (
            prepared.model_copy(deep=True),
            access.model_copy(deep=True),
            context.model_copy(deep=True),
            query,
        )
        return prepared

    def _prune_prepared(self) -> None:
        while len(self._prepared) >= self._MAX_PREPARED:
            self._prepared.pop(next(iter(self._prepared)))

    @staticmethod
    def _validate_targets(requested: list[KBTarget], pinned: list[PinnedKBTarget]) -> None:
        if len(requested) != len(pinned) or any(
            original.kb_id != actual.kb_id
            or (original.version_id is not None and original.version_id != actual.version_id)
            for original, actual in zip(requested, pinned, strict=True)
        ):
            raise ValueError("snapshot resolution changed the requested targets")

    async def select(
        self,
        query: str,
        prepared: PreparedSelection,
        context: RoutingContext,
        binding: InferenceBinding,
        *,
        full_retrieval_top_k: int | None = None,
    ) -> SelectionResult:
        result, _ = await self.select_with_candidates(
            query,
            prepared,
            context,
            binding,
            full_retrieval_top_k=full_retrieval_top_k,
        )
        return result

    async def select_with_candidates(
        self,
        query: str,
        prepared: PreparedSelection,
        context: RoutingContext,
        binding: InferenceBinding,
        *,
        full_retrieval_top_k: int | None = None,
        retrieval_query: str | None = None,
    ) -> tuple[SelectionResult, dict[str, list[Hit]] | None]:
        """Consume a prepared selection; optionally retrieve with another query.

        ``query`` still identifies the prepared capture (authorization and
        candidate pinning), while ``retrieval_query`` may be a rewritten search
        string. The selected KBs and versions never depend on that string.
        """
        capture = self._prepared.pop(prepared.prepared_id, None)
        if capture is None or capture[0] != prepared:
            raise PermissionDenied("use prepared knowledge selection")
        if capture[2] != context or capture[3] != query:
            raise PermissionDenied("use prepared knowledge selection")
        access = capture[1]
        search_query = query if retrieval_query is None else retrieval_query
        if not search_query.strip():
            raise ValidationFailed()
        if isinstance(prepared.requested, ExplicitSelection):
            explicit_hits = (
                await self._retrieve_candidates(
                    search_query, prepared, binding, access, top_k=full_retrieval_top_k
                )
                if full_retrieval_top_k is not None
                else None
            )
            return (
                SelectionResult(
                    status=SelectionStatus.RESOLVED,
                    mode="explicit",
                    targets=prepared.pinned_targets,
                    reason="explicit authorized targets pinned to immutable versions",
                ),
                explicit_hits,
            )
        if not prepared.ranked:
            return (
                SelectionResult(
                    status=SelectionStatus.NO_MATCH,
                    mode="auto",
                    reason="no matching catalog description",
                ),
                None,
            )
        if {item.kb_id for item in prepared.ranked} != {
            item.kb_id for item in prepared.pinned_targets
        }:
            raise ValueError("unresolved ranked candidate")
        maximum = prepared.requested.max_kbs or (20 if self._broaden_candidates else 1)
        candidate_hits: dict[str, list[Hit]] | None = None
        if full_retrieval_top_k is not None:
            candidate_hits = await self._retrieve_candidates(
                search_query, prepared, binding, access, top_k=full_retrieval_top_k
            )
            probes = []
            for target in prepared.pinned_targets:
                hits = candidate_hits[target.kb_id]
                # Legacy vector routing requires the common bound scorer.
                # Expanded routing keeps zero-overlap hits as candidates and
                # leaves reranking to the one merged pool.
                vector_backed = False
                if not self._broaden_candidates:
                    search_scope = await self._snapshots.search_scope(target, access)
                    vector_backed = search_scope.vector_index_ref is not None
                score = await self._relevance(
                    search_query, hits, binding, vector_backed=vector_backed,
                )
                probes.append(
                    ProbeResult(
                        kb_id=target.kb_id,
                        version_id=target.version_id,
                        has_evidence=bool(hits) and (self._broaden_candidates or score > 0),
                        score=score,
                    )
                )
        else:
            budget = ProbeBudget(max_kbs=len(prepared.pinned_targets), max_chunks_per_kb=5)
            probes = await self.probe(
                search_query,
                ResolvedScope(scope_id=prepared.prepared_id, targets=prepared.pinned_targets),
                budget,
                binding,
                access=access,
            )
        result = self.decide(prepared.ranked, probes, maximum)
        return result, candidate_hits

    async def _retrieve_candidates(
        self,
        query: str,
        prepared: PreparedSelection,
        binding: InferenceBinding,
        access: AccessScope,
        *,
        top_k: int,
    ) -> dict[str, list[Hit]]:
        results: dict[str, list[Hit]] = {}
        fetch = getattr(self._retriever, "fetch_k", None)
        candidate_k = fetch(top_k) if callable(fetch) else top_k

        async def _one(target: PinnedKBTarget) -> None:
            search_scope = await self._snapshots.search_scope(target, access)
            if (search_scope.kb_id, search_scope.version_id) != (
                target.kb_id,
                target.version_id,
            ):
                raise ValueError("snapshot reader changed the pinned target")
            pinned_scope = ResolvedScope(
                scope_id=prepared.prepared_id,
                targets=[target],
            )
            hits = await self._retriever.retrieve(
                query,
                search_scope,
                binding,
                candidate_k,
                rerank=False,
                access=access,
                resolved_scope=pinned_scope,
                evidence_reader=_PinnedChunkReader(self._snapshots, pinned_scope),
            )
            if len(hits) > candidate_k or any(
                (hit.kb_id, hit.version_id) != (target.kb_id, target.version_id)
                for hit in hits
            ):
                raise ValueError("candidate retrieval returned invalid evidence")
            results[target.kb_id] = list(hits)

        await asyncio.gather(*(_one(target) for target in prepared.pinned_targets))
        return results

    async def rank_candidates(
        self,
        query: str,
        descriptors: list[KBDescriptor],
        context: RoutingContext,
    ) -> list[RankedKB]:
        if not isinstance(context, RoutingContext):
            from qa_contracts.errors import FeatureNotImplemented

            raise FeatureNotImplemented("knowledge candidate ranking")
        terms = _terms(query)
        if not terms:
            return []
        context_terms: set[str] = set()
        for question in context.user_questions:
            context_terms.update(_terms(question))
        # Current wording carries full weight; previous user questions can
        # disambiguate follow-ups but cannot replace a nonmatching current turn.
        routing_terms = terms | context_terms
        ranked: list[RankedKB] = []
        for item in descriptors:
            if not item.version_id:
                continue
            values = [item.name, item.description, *item.domain_tags, *item.routing_examples]
            coverage = max(
                (
                    (len(terms & _terms(value)) + 0.25 * len(context_terms & _terms(value)))
                    / len(routing_terms)
                    for value in values
                ),
                default=0,
            )
            if coverage > 0:
                ranked.append(
                    RankedKB(kb_id=item.kb_id, score=coverage, reason="catalog term match")
                )
        return sorted(ranked, key=lambda item: (-item.score, item.kb_id))

    async def probe(
        self,
        query: str,
        scope: ResolvedScope,
        budget: ProbeBudget,
        binding: InferenceBinding,
        *,
        access: AccessScope | None = None,
    ) -> list[ProbeResult]:
        if access is None:
            raise PermissionDenied("probe knowledge base")
        if len(scope.targets) != len({target.kb_id for target in scope.targets}):
            raise ValueError("probe targets must have unique knowledge bases")
        if len(scope.targets) > budget.max_kbs:
            raise ValueError("probe budget is smaller than the pinned targets")
        if any(target.kb_id not in access.kb_ids for target in scope.targets):
            raise PermissionDenied("probe knowledge base")
        async def _one(target: PinnedKBTarget) -> ProbeResult:
            search_scope = await self._snapshots.search_scope(target, access)
            if (search_scope.kb_id, search_scope.version_id) != (target.kb_id, target.version_id):
                raise ValueError("snapshot reader changed the pinned target")
            pinned_scope = ResolvedScope(
                scope_id=scope.scope_id,
                targets=[target],
                policy_version=scope.policy_version,
                resolved_at=scope.resolved_at,
            )
            probe_reader = _PinnedChunkReader(self._snapshots, pinned_scope)
            probe_options = {"rerank": False} if self._broaden_candidates else {}
            hits = await self._retriever.retrieve(
                query,
                search_scope,
                binding,
                budget.max_chunks_per_kb,
                **probe_options,
                access=access,
                resolved_scope=pinned_scope,
                evidence_reader=probe_reader,
            )
            if len(hits) > budget.max_chunks_per_kb:
                raise ValueError("probe exceeded its per-KB chunk budget")
            if any(
                (hit.kb_id, hit.version_id) != (target.kb_id, target.version_id) for hit in hits
            ):
                raise ValueError("probe returned hits outside the pinned snapshot")
            score = await self._relevance(
                query, hits, binding,
                vector_backed=search_scope.vector_index_ref is not None,
            )
            return ProbeResult(
                kb_id=target.kb_id,
                version_id=target.version_id,
                has_evidence=bool(hits) and (self._broaden_candidates or score > 0),
                score=score,
            )

        # The complete candidate set shares a single deadline and bounded fanout.
        # A timed-out or failed probe aborts routing rather than becoming no_match.
        async with asyncio.timeout(budget.timeout_ms / 1000):
            outcomes = await asyncio.gather(
                *(_one(target) for target in scope.targets), return_exceptions=True
            )
        failures = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
        if failures:
            raise failures[0]
        return outcomes

    async def _relevance(
        self, query: str, hits: list[Hit], binding: InferenceBinding,
        *, vector_backed: bool = False,
    ) -> float:
        """Preserve common scores; expanded routing passes candidates to selection."""
        if vector_backed and not self._broaden_candidates:
            # The capability gate cannot depend on the query text or hit count:
            # missing the common scorer is an error, never a business no_match.
            binding.require_role(ModelRole.RERANKER)
            method = getattr(self._retriever, "semantic_relevance", None)
            if method is None:
                raise ModelCapabilityMissing(ModelRole.RERANKER.value)
            return float(await method(query, hits, binding))
        if not hits:
            return 0.0
        terms = _terms(query)
        return (
            max(len(terms & _terms(hit.text)) / len(terms) for hit in hits)
            if terms else 0.0
        )

    def decide(
        self,
        ranked: list[RankedKB],
        probes: list[ProbeResult],
        max_kbs: int,
    ) -> SelectionResult:
        if max_kbs < 1:
            raise ValueError("max_kbs must be positive")
        if any(item.failed for item in probes):
            raise ValueError("candidate probe failed; selection cannot proceed")
        scores = {item.kb_id: item.score for item in ranked}
        if len(scores) != len(ranked) or set(scores) != {item.kb_id for item in probes}:
            raise ValueError("probe set differs from the prepared candidates")
        if self._broaden_candidates:
            relevant = sorted(
                (item for item in probes if item.has_evidence),
                key=lambda item: (-item.score, -scores[item.kb_id], item.kb_id),
            )[:max_kbs]
            if not relevant:
                return SelectionResult(
                    status=SelectionStatus.NO_MATCH,
                    mode="auto",
                    reason="no retrieved evidence in authorized candidates",
                )
            return SelectionResult(
                status=SelectionStatus.RESOLVED,
                mode="auto",
                targets=[
                    PinnedKBTarget(kb_id=item.kb_id, version_id=item.version_id)
                    for item in relevant
                ],
                reason="bounded authorized evidence candidates selected for common ranking",
            )
        relevant = sorted(
            (item for item in probes if item.has_evidence and item.score > 0),
            key=lambda item: (-item.score, -scores[item.kb_id], item.kb_id),
        )
        if not relevant:
            return SelectionResult(
                status=SelectionStatus.NO_MATCH,
                mode="auto",
                reason="no keyword evidence in authorized candidates",
            )
        if len(relevant) > max_kbs or (
            len(relevant) > 1
            and relevant[0].score == relevant[1].score
            and scores[relevant[0].kb_id] == scores[relevant[1].kb_id]
        ):
            return SelectionResult(
                status=SelectionStatus.NEEDS_CLARIFICATION,
                mode="auto",
                reason="multiple candidate knowledge bases have evidence; narrow the selection",
            )
        return SelectionResult(
            status=SelectionStatus.RESOLVED,
            mode="auto",
            targets=[
                PinnedKBTarget(kb_id=item.kb_id, version_id=item.version_id) for item in relevant
            ],
            reason="catalog match confirmed by keyword evidence",
        )
