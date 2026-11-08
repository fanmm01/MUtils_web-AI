"""Pinned-snapshot keyword/vector retrieval and fair cross-KB merging."""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import unicodedata
from typing import TYPE_CHECKING

from qa_contracts.answers import Hit
from qa_contracts.errors import FeatureNotImplemented, ModelCapabilityMissing, PermissionDenied
from qa_contracts.knowledge import SearchScope
from qa_contracts.models import EmbeddingProfile, InferenceBinding, ModelRole, RoleBinding
from qa_contracts.operations import AccessScope
from qa_contracts.selection import PinnedKBTarget, ProfileGroup, ResolvedScope

if TYPE_CHECKING:
    from qa_contracts.ports import (
        Embedder,
        EmbeddingCache,
        KeywordReader,
        Reranker,
        SnapshotReader,
        VectorReader,
    )

_TERM = re.compile(r"[㐀-鿿]+|[a-z0-9_]+(?:[-./][a-z0-9_]+)*")
_RRF_K = 60


def _validated_rerank(
    hits: list[Hit], ranked: list[Hit], *, source: str
) -> list[Hit]:
    expected = {(hit.kb_id, hit.version_id, hit.chunk_id): hit for hit in hits}
    actual = [(hit.kb_id, hit.version_id, hit.chunk_id) for hit in ranked]
    if len(actual) != len(set(actual)) or set(actual) != set(expected):
        raise ValueError(f"{source} reranker must preserve the complete candidate set")
    if any(not math.isfinite(hit.score) for hit in ranked):
        raise ValueError(f"{source} reranker returned a non-finite score")
    result = []
    for hit in ranked:
        original = expected[(hit.kb_id, hit.version_id, hit.chunk_id)]
        if (
            hit.revision_id != original.revision_id
            or hit.content_hash != original.content_hash
            or hit.text != original.text
            or hit.locator != original.locator
        ):
            raise ValueError(f"{source} reranker changed immutable chunk provenance")
        result.append(original.model_copy(update={"score": hit.score}))
    return result


def _terms(text: str) -> set[str]:
    result: set[str] = set()
    for match in _TERM.finditer(unicodedata.normalize("NFKC", text).casefold()):
        token = match.group()
        if "㐀" <= token[0] <= "鿿" and len(token) > 1:
            result.update(token[i : i + 2] for i in range(len(token) - 1))
        else:
            result.add(token)
    return result


def _validate_vector(vector: list[float], profile: EmbeddingProfile) -> None:
    if len(vector) != profile.dimension or not vector or any(
        not math.isfinite(value) for value in vector
    ):
        raise ValueError("embedding vector does not match its pinned profile")
    if not any(value != 0 for value in vector):
        raise ValueError("embedding vector must not be zero")


class HybridRetriever:
    """Fuse keyword and semantic ranks only within one pinned KB snapshot."""

    def __init__(
        self,
        *,
        keyword_reader: KeywordReader,
        vector_reader: VectorReader | None = None,
        embedder: Embedder | None = None,
        embedding_cache: EmbeddingCache | None = None,
        reranker: Reranker | None = None,
        evidence_reader: object | None = None,
    ) -> None:
        self._keyword_reader = keyword_reader
        self._vector_reader = vector_reader
        self._embedder = embedder
        self._embedding_cache = embedding_cache
        self._reranker = reranker
        self._evidence_reader = evidence_reader

    @staticmethod
    def _validate_query_binding(scope: SearchScope, binding: InferenceBinding) -> EmbeddingProfile:
        profile = scope.embedding_fingerprint
        if scope.vector_index_ref is None or profile is None:
            raise ValueError("vector scope requires an index and embedding fingerprint")
        candidate = binding.require_embedder(scope.kb_id, scope.version_id)
        if candidate.fingerprint != profile.fingerprint():
            raise ValueError("query embedding does not match the pinned vector profile")
        if candidate.binding.identity != profile.identity:
            raise ValueError("query embedder identity does not match the pinned vector profile")
        return profile

    async def query_vector(
        self,
        query: str,
        scope: SearchScope,
        binding: InferenceBinding,
        *,
        embedder: Embedder | None = None,
    ) -> list[float] | None:
        if scope.vector_index_ref is None:
            return None
        profile = self._validate_query_binding(scope, binding)
        candidate = binding.require_embedder(scope.kb_id, scope.version_id)
        selected_embedder = embedder or self._embedder
        if selected_embedder is None:
            raise ModelCapabilityMissing(ModelRole.EMBEDDER.value)
        cache_key = self.embedding_cache_key(query, profile)
        if self._embedding_cache is not None:
            cached = await self._embedding_cache.get_many([cache_key])
            vector = cached.get(cache_key)
            if vector is not None:
                _validate_vector(vector, profile)
                return vector
        vectors = await selected_embedder.embed([query], profile, candidate.binding)
        if len(vectors) != 1:
            raise ValueError("embedder must return one vector per input text")
        _validate_vector(vectors[0], profile)
        if self._embedding_cache is not None:
            await self._embedding_cache.put_many({cache_key: vectors[0]})
        return vectors[0]

    @staticmethod
    def embedding_cache_key(query: str, profile: EmbeddingProfile) -> str:
        query_digest = hashlib.sha256(query.encode("utf-8")).hexdigest()
        return f"embedding:{profile.fingerprint()}:{query_digest}"

    async def retrieve(
        self,
        query: str,
        scope: SearchScope,
        binding: InferenceBinding,
        k: int,
        *,
        query_vector: list[float] | None = None,
        rerank: bool = True,
        access: AccessScope | None = None,
        resolved_scope: ResolvedScope | None = None,
        evidence_reader: object | None = None,
    ) -> list[Hit]:
        if k < 1:
            raise ValueError("top_k must be positive")
        if not isinstance(scope, SearchScope) or not hasattr(self._keyword_reader, "search"):
            raise FeatureNotImplemented("hybrid retrieval")
        keyword_hits = await self._keyword_reader.search(query, scope, k)
        self._validate_hits(keyword_hits, scope)
        semantic_hits: list[Hit] = []
        if scope.vector_index_ref is not None:
            if self._vector_reader is None:
                raise ModelCapabilityMissing(ModelRole.EMBEDDER.value)
            profile = self._validate_query_binding(scope, binding)
            vector = query_vector
            if vector is None:
                vector = await self.query_vector(query, scope, binding)
            if vector is None:
                raise ValueError("vector snapshot requires a query embedding")
            _validate_vector(vector, profile)
            if not hasattr(self._vector_reader, "search_authorized"):
                raise FeatureNotImplemented("authorized dense vector reader")
            if access is None or not isinstance(resolved_scope, ResolvedScope):
                raise PermissionDenied("retrieve dense evidence")
            expected_targets = [PinnedKBTarget(kb_id=scope.kb_id, version_id=scope.version_id)]
            if resolved_scope.targets != expected_targets:
                raise PermissionDenied("retrieve dense evidence")
            selected_reader = evidence_reader or self._evidence_reader
            if selected_reader is None or not hasattr(selected_reader, "load_chunks"):
                raise FeatureNotImplemented("authorized revision evidence reader")
            semantic_hits = await self._vector_reader.search_authorized(
                vector,
                scope,
                k,
                resolved_scope=resolved_scope,
                access=access,
                evidence_reader=selected_reader,
            )
            self._validate_hits(semantic_hits, scope)
        hits = self.fuse(keyword_hits, semantic_hits)
        candidates = hits[: max(k * 3, k)]
        if rerank:
            candidates = await self.rerank(query, candidates, binding)
        return candidates[:k]

    @staticmethod
    def _validate_hits(hits: list[Hit], scope: SearchScope) -> None:
        keys: set[tuple[str, str, str]] = set()
        for hit in hits:
            if (hit.kb_id, hit.version_id) != (scope.kb_id, scope.version_id):
                raise ValueError("retriever returned a hit outside the pinned snapshot")
            key = (hit.kb_id, hit.version_id, hit.chunk_id)
            if key in keys:
                raise ValueError("retriever returned duplicate chunks")
            keys.add(key)

    def fuse(self, keyword: list[Hit], semantic: list[Hit]) -> list[Hit]:
        fused: dict[tuple[str, str, str], tuple[Hit, float, int]] = {}
        for hits in (keyword, semantic):
            for rank, hit in enumerate(hits, start=1):
                key = (hit.kb_id, hit.version_id, hit.chunk_id)
                previous = fused.get(key)
                if previous is not None and (
                    previous[0].text != hit.text
                    or previous[0].revision_id != hit.revision_id
                    or previous[0].content_hash != hit.content_hash
                    or previous[0].locator != hit.locator
                ):
                    raise ValueError("retrieval channels disagree on immutable chunk provenance")
                contribution = 1.0 / (_RRF_K + rank)
                if previous is None:
                    fused[key] = (hit, contribution, len(fused))
                else:
                    fused[key] = (previous[0], previous[1] + contribution, previous[2])
        ordered = sorted(fused.values(), key=lambda row: (-row[1], row[2], row[0].chunk_id))
        return [hit.model_copy(update={"score": score}) for hit, score, _ in ordered]

    def deduplicate(self, hits: list[Hit]) -> list[Hit]:
        seen: set[tuple[str, str, str]] = set()
        result = []
        for hit in hits:
            key = (hit.kb_id, hit.version_id, hit.chunk_id)
            if key not in seen:
                result.append(hit)
                seen.add(key)
        return result

    async def rerank(self, query: str, hits: list[Hit], binding: InferenceBinding) -> list[Hit]:
        if self._reranker is None or not hits:
            return hits
        if not any(item.role == ModelRole.RERANKER for item in binding.roles):
            return hits
        role_binding = binding.require_role(ModelRole.RERANKER)
        ranked = await self._reranker.rank(query, hits, role_binding)
        return _validated_rerank(hits, ranked, source="retrieval")


class FederatedRetriever:
    """Attempt every pinned KB and merge on a shared textual relevance scale."""

    def __init__(
        self,
        *,
        retriever: HybridRetriever,
        snapshots: SnapshotReader,
        embedder: Embedder | None = None,
        embedding_cache: EmbeddingCache | None = None,
    ) -> None:
        self._retriever = retriever
        self._snapshots = snapshots
        self._embedder = embedder
        self._reranker = retriever._reranker
        self._embedding_cache = embedding_cache or retriever._embedding_cache
        self._evidence_reader = retriever._evidence_reader

    async def retrieve(
        self,
        query: str,
        scope: ResolvedScope,
        binding: InferenceBinding,
        k: int,
        *,
        access: AccessScope | None = None,
        resolved_scope: ResolvedScope | None = None,
        evidence_reader: object | None = None,
    ) -> list[Hit]:
        if k < 1:
            raise ValueError("top_k must be positive")
        if not isinstance(scope, ResolvedScope):
            raise FeatureNotImplemented("federated retrieval")
        if access is None:
            raise PermissionDenied("retrieve knowledge base")
        if resolved_scope is not None and (
            resolved_scope.scope_id != scope.scope_id
            or resolved_scope.targets != scope.targets
        ):
            raise PermissionDenied("retrieve knowledge base")
        if any(target.kb_id not in access.kb_ids for target in scope.targets):
            raise PermissionDenied("retrieve knowledge base")
        if len(scope.targets) != len({target.kb_id for target in scope.targets}):
            raise ValueError("resolved scope contains duplicate knowledge bases")

        search_scopes = await asyncio.gather(
            *(self._search_scope(target, access) for target in scope.targets)
        )
        vectors = await self._query_vectors(query, scope, search_scopes, binding)

        async def _retrieve_target(target, search_scope):
            if search_scope.vector_index_ref is not None:
                profile = self._retriever._validate_query_binding(search_scope, binding)
                key = self._vector_group_key(profile)
            else:
                key = ""
            hits = await self._retriever.retrieve(
                query,
                search_scope,
                binding,
                k,
                query_vector=vectors.get(key),
                rerank=False,
                access=access,
                resolved_scope=ResolvedScope(
                    scope_id=scope.scope_id,
                    targets=[target],
                    policy_version=scope.policy_version,
                    resolved_at=scope.resolved_at,
                ),
                evidence_reader=evidence_reader or self._retriever._evidence_reader,
            )
            return target.kb_id, hits

        outcomes = await asyncio.gather(
            *(
                _retrieve_target(target, search_scope)
                for target, search_scope in zip(scope.targets, search_scopes, strict=True)
            ),
            return_exceptions=True,
        )
        failures = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
        if failures:
            raise failures[0]
        per_kb = dict(outcomes)
        all_candidates = self._merge_all(query, per_kb)
        if self._reranker is not None and all_candidates and any(
            item.role == ModelRole.RERANKER for item in binding.roles
        ):
            role_binding = binding.require_role(ModelRole.RERANKER)
            ranked = await self._reranker.rank(query, all_candidates, role_binding)
            all_candidates = _validated_rerank(all_candidates, ranked, source="federated")
        return all_candidates[:k]

    async def _search_scope(self, target, access: AccessScope) -> SearchScope:
        search_scope = await self._snapshots.search_scope(target, access)
        if (search_scope.kb_id, search_scope.version_id) != (target.kb_id, target.version_id):
            raise ValueError("snapshot reader returned a different pinned version")
        return search_scope

    @staticmethod
    def _vector_group_key(profile: EmbeddingProfile) -> str:
        return profile.fingerprint()

    async def _query_vectors(
        self,
        query: str,
        scope: ResolvedScope,
        search_scopes: list[SearchScope],
        binding: InferenceBinding,
    ) -> dict[str, list[float]]:
        groups: dict[str, tuple[EmbeddingProfile, RoleBinding]] = {}
        for target, search_scope in zip(scope.targets, search_scopes, strict=True):
            if search_scope.vector_index_ref is None:
                continue
            profile = search_scope.embedding_fingerprint
            if profile is None:
                raise ValueError("vector snapshot has no embedding fingerprint")
            candidate = binding.require_embedder(target.kb_id, target.version_id)
            if (
                candidate.fingerprint != profile.fingerprint()
                or candidate.binding.identity != profile.identity
            ):
                raise ValueError("candidate embedder does not match the pinned snapshot profile")
            key = self._vector_group_key(profile)
            groups.setdefault(key, (profile, candidate.binding))
        if not groups:
            return {}
        embedder = self._embedder or self._retriever._embedder
        if embedder is None:
            raise ModelCapabilityMissing(ModelRole.EMBEDDER.value)

        async def _embed(key: str, profile: EmbeddingProfile, role_binding: RoleBinding):
            cache_key = HybridRetriever.embedding_cache_key(query, profile)
            if self._embedding_cache is not None:
                cached = await self._embedding_cache.get_many([cache_key])
                vector = cached.get(cache_key)
                if vector is not None:
                    _validate_vector(vector, profile)
                    return key, vector
            vectors = await embedder.embed([query], profile, role_binding)
            if len(vectors) != 1:
                raise ValueError("embedder must return one vector per input text")
            _validate_vector(vectors[0], profile)
            if self._embedding_cache is not None:
                await self._embedding_cache.put_many({cache_key: vectors[0]})
            return key, vectors[0]

        outcomes = await asyncio.gather(
            *(
                _embed(key, profile, role_binding)
                for key, (profile, role_binding) in groups.items()
            ),
            return_exceptions=True,
        )
        failures = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
        if failures:
            raise failures[0]
        return dict(outcomes)

    async def group_profiles(
        self, scope: ResolvedScope, access: AccessScope
    ) -> list[ProfileGroup]:
        """Describe the exact immutable embedding fingerprints in a pinned scope."""
        if any(target.kb_id not in access.kb_ids for target in scope.targets):
            raise PermissionDenied("retrieve knowledge base")
        scopes = await asyncio.gather(
            *(self._search_scope(target, access) for target in scope.targets)
        )
        grouped: dict[str, list[str]] = {}
        for target, search_scope in zip(scope.targets, scopes, strict=True):
            profile = search_scope.embedding_fingerprint
            if search_scope.vector_index_ref is not None and profile is not None:
                grouped.setdefault(profile.fingerprint(), []).append(target.kb_id)
        return [
            ProfileGroup(embedding_profile=fingerprint, kb_ids=kb_ids)
            for fingerprint, kb_ids in sorted(grouped.items())
        ]

    async def merge(
        self,
        query: str,
        per_kb: dict[str, list[Hit]],
        k: int,
        binding: InferenceBinding,
    ) -> list[Hit]:
        if k < 1:
            raise ValueError("top_k must be positive")
        return self._merge_all(query, per_kb)[:k]

    def _merge_all(self, query: str, per_kb: dict[str, list[Hit]]) -> list[Hit]:
        terms = _terms(query)
        ranked: list[tuple[float, int, int, Hit]] = []
        for kb_position, (kb_id, hits) in enumerate(per_kb.items()):
            for position, hit in enumerate(hits):
                if hit.kb_id != kb_id:
                    raise ValueError("retriever returned a different knowledge base")
                score = len(terms & _terms(hit.text)) / len(terms) if terms else 0.0
                ranked.append(
                    (score, position, kb_position, hit.model_copy(update={"score": score}))
                )
        ranked.sort(key=lambda row: (-row[0], row[1], row[2], row[3].chunk_id))
        return self.deduplicate_preserving_sources([row[3] for row in ranked])

    def deduplicate_preserving_sources(self, hits: list[Hit]) -> list[Hit]:
        return self._retriever.deduplicate(hits)
