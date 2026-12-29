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
from qa_contracts.retrieval_text import CONTEXTUAL_KEYWORD_PROFILE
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
_MAX_FETCH_K = 100


def _channel_hits(hits: list[Hit], channel: str) -> list[Hit]:
    """Keep the reader's one-based rank when scores change downstream."""
    return [
        hit.model_copy(
            update={
                "retrieval_sources": list(dict.fromkeys([*hit.retrieval_sources, channel])),
                "channel_ranks": {**hit.channel_ranks, channel: rank},
                "channel_scores": {**hit.channel_scores, channel: hit.score},
            }
        )
        for rank, hit in enumerate(hits, start=1)
    ]


def _validated_rerank(
    hits: list[Hit], ranked: list[Hit], *, source: str, preserve_ties: bool = False,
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
        result.append(original.model_copy(update={
            "score": hit.score,
            "channel_scores": {**original.channel_scores, "rerank": hit.score},
        }))
    if preserve_ties:
        positions = {identity: index for index, identity in enumerate(expected)}
        result.sort(key=lambda hit: (
            -hit.score, positions[(hit.kb_id, hit.version_id, hit.chunk_id)],
        ))
    return result


def _idf_weights(documents: list[set[str]], terms: set[str]) -> dict[str, float]:
    """BM25-style inverse document frequency over the pooled candidate pool.

    The federated merge needs one metric comparable across knowledge bases, so
    it cannot reuse a per-index BM25 score: every index computes its own
    document frequencies. Plain coverage is shared but blind — it weights a
    filler word such as 如何 exactly like a rare entity such as d100, so a
    chunk that merely echoes the question's phrasing outranks the chunk that
    actually defines the term asked about. Weighting each covered term by how
    rare it is *within the pool being merged* keeps the metric shared and
    restores that discrimination. Because the pool holds every candidate KB,
    the weights are identical for all of them.
    """
    total = len(documents)
    weights: dict[str, float] = {}
    for term in terms:
        frequency = sum(1 for document in documents if term in document)
        weights[term] = math.log1p(
            (total - frequency + 0.5) / (frequency + 0.5)
        )
    return weights


def _merge_terms(text: str) -> set[str]:
    """Topical terms of one query or chunk, for the federated merge score.

    ``_terms`` is the right vocabulary for indexing *within* one snapshot,
    where every chunk was tokenized the same way. Ranking a merged pool is a
    different job, and the raw tokenizer costs it twice:

    * question scaffolding (如何) is weighted exactly like the entity asked
      about, so any chunk that happens to echo the phrasing scores high;
    * sliding Han bigrams manufacture tokens across word boundaries (何掷 in
      d100如何掷骰), and such a token is rare by accident, which inflates its
      IDF precisely where there is no meaning.

    So the merge drops the shared function-word/quantifier list before
    deriving bigrams, keeps Latin/number tokens whole (``d100``, ``2d6``), and
    requires a shared token to be a real two-character Han sequence.
    """
    from .evidence import EvidenceGuard

    return EvidenceGuard._topical_terms(text)


def _coverage(query: str, text: str) -> float:
    terms = _terms(query)
    if not terms:
        return 0.0
    return len(terms & _terms(text)) / len(terms)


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

    #: Deployment-level arm selection; ``auto`` is the historical behaviour.
    RETRIEVAL_MODES = ("auto", "keyword", "vector", "fusion", "fusion_rerank")

    def __init__(
        self,
        *,
        keyword_reader: KeywordReader,
        vector_reader: VectorReader | None = None,
        embedder: Embedder | None = None,
        embedding_cache: EmbeddingCache | None = None,
        reranker: Reranker | None = None,
        evidence_reader: object | None = None,
        retrieval_fetch_k: int | None = None,
    ) -> None:
        if retrieval_fetch_k is not None and (
            type(retrieval_fetch_k) is not int or not 1 <= retrieval_fetch_k <= _MAX_FETCH_K
        ):
            raise ValueError(f"retrieval_fetch_k must be between 1 and {_MAX_FETCH_K}")
        self._retrieval_fetch_k = retrieval_fetch_k
        self._keyword_reader = keyword_reader
        self._vector_reader = vector_reader
        self._embedder = embedder
        self._embedding_cache = embedding_cache
        self._reranker = reranker
        self._evidence_reader = evidence_reader
        self._retrieval_mode = "auto"

    def set_retrieval_mode(self, mode: str) -> None:
        """Select one retrieval arm for this deployment (never per request).

        ``auto`` reproduces the original behaviour exactly. An explicit arm is
        enforced: a snapshot that cannot serve it raises instead of degrading to
        another arm, otherwise an ablation report would describe a mode that
        never ran.
        """
        if mode not in self.RETRIEVAL_MODES:
            raise ValueError(
                "retrieval mode must be one of " + ", ".join(self.RETRIEVAL_MODES)
            )
        self._retrieval_mode = mode

    @property
    def retrieval_mode(self) -> str:
        return self._retrieval_mode

    @property
    def retrieval_fetch_k(self) -> int | None:
        return self._retrieval_fetch_k

    def fetch_k(self, k: int) -> int:
        """Per-channel recall budget; ``None`` keeps historical caller limits."""
        if k < 1:
            raise ValueError("top_k must be positive")
        if self._retrieval_fetch_k is None:
            return k
        return min(max(k, self._retrieval_fetch_k), _MAX_FETCH_K)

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
        mode = self._retrieval_mode
        fetch_k = self.fetch_k(k)
        if mode == "keyword":
            # Forced keyword arm: search only BM25, even over a vector snapshot.
            keyword_hits = await self._keyword_reader.search(query, scope, fetch_k)
            self._validate_hits(keyword_hits, scope)
            return _channel_hits(keyword_hits[:fetch_k], "keyword")[:k]
        if mode in {"vector", "fusion", "fusion_rerank"} and scope.vector_index_ref is None:
            # Refuse instead of silently searching keywords: the ablation arm
            # would otherwise be a lie.
            raise ModelCapabilityMissing(ModelRole.EMBEDDER.value)
        keyword_hits: list[Hit] = []
        if mode == "auto" or mode in {"fusion", "fusion_rerank"}:
            keyword_hits = await self._keyword_reader.search(query, scope, fetch_k)
            self._validate_hits(keyword_hits, scope)
            keyword_hits = _channel_hits(keyword_hits[:fetch_k], "keyword")
        semantic_hits: list[Hit] = []
        if mode != "keyword" and scope.vector_index_ref is not None:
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
                fetch_k,
                resolved_scope=resolved_scope,
                access=access,
                evidence_reader=selected_reader,
            )
            self._validate_hits(semantic_hits, scope)
            semantic_hits = _channel_hits(semantic_hits[:fetch_k], "dense")
        if mode == "vector":
            # Vector-only arm: no keyword channel, no RRF.
            candidates = semantic_hits
            return candidates[:k]
        hits = self.fuse(keyword_hits, semantic_hits)
        # With explicit recall enabled, every fetched candidate participates in
        # the common rerank. The historical path keeps its original pool size.
        candidates = hits if self._retrieval_fetch_k is not None else hits[: max(k * 3, k)]
        if mode == "fusion_rerank":
            if not rerank:
                # The federated path sets this so the merged pool is reranked
                # exactly once, globally, instead of once per KB plus again.
                return candidates[:k]
            # A forced rerank arm must actually rerank; falling back to plain
            # fusion would misreport the arm's effect.
            if self._reranker is None or not any(
                item.role == ModelRole.RERANKER for item in binding.roles
            ):
                raise ModelCapabilityMissing(ModelRole.RERANKER.value)
            candidates = await self.rerank(query, candidates, binding)
            return candidates[:k]
        if mode == "fusion":
            # Plain RRF arm: reranking here would make it indistinguishable
            # from ``fusion_rerank`` in an ablation.
            return candidates[:k]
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
        for channel, hits in (("keyword", keyword), ("dense", semantic)):
            for rank, hit in enumerate(_channel_hits(hits, channel), start=1):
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
                    original = previous[0]
                    merged = original.model_copy(
                        update={
                            "retrieval_sources": list(
                                dict.fromkeys([*original.retrieval_sources, *hit.retrieval_sources])
                            ),
                            "channel_ranks": {**original.channel_ranks, **hit.channel_ranks},
                            "channel_scores": {**original.channel_scores, **hit.channel_scores},
                        }
                    )
                    fused[key] = (merged, previous[1] + contribution, previous[2])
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

    async def semantic_relevance(
        self, query: str, hits: list[Hit], binding: InferenceBinding
    ) -> float:
        """A public relevance score produced by one bound role for any KB.

        Every candidate KB is scored by the *same* reranker binding, so the
        numbers are comparable even when the KBs use different embedding models
        or dimensions. Per-KB cosine is deliberately not used: cosines from two
        different models are not on the same scale.

        A deployment without a reranker role cannot claim semantic matching; it
        raises instead of silently substituting lexical overlap.
        """
        if not hits:
            return 0.0
        if self._reranker is None or not any(
            item.role == ModelRole.RERANKER for item in binding.roles
        ):
            raise ModelCapabilityMissing(ModelRole.RERANKER.value)
        role_binding = binding.require_role(ModelRole.RERANKER)
        ranked = await self._reranker.rank(query, list(hits), role_binding)
        validated = _validated_rerank(list(hits), ranked, source="semantic_relevance")
        scores = [float(hit.score) for hit in validated]
        if any(score < 0 for score in scores):
            raise ValueError("reranker returned a negative relevance score")
        return max(scores)

    async def rerank(self, query: str, hits: list[Hit], binding: InferenceBinding) -> list[Hit]:
        if self._reranker is None or not hits:
            return hits
        if not any(item.role == ModelRole.RERANKER for item in binding.roles):
            return hits
        role_binding = binding.require_role(ModelRole.RERANKER)
        ranked = await self._reranker.rank(query, hits, role_binding)
        return _validated_rerank(
            hits, ranked, source="retrieval", preserve_ties=self.retrieval_fetch_k is not None,
        )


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
        self._retrieval_mode = "auto"

    def set_retrieval_mode(self, mode: str) -> None:
        """Accept the deployment's arm selection; the inner retriever follows.

        Keeping both objects in sync means the per-KB path and the cross-KB
        merge can never run different arms.
        """
        if mode not in HybridRetriever.RETRIEVAL_MODES:
            raise ValueError(
                "retrieval mode must be one of "
                + ", ".join(HybridRetriever.RETRIEVAL_MODES)
            )
        self._retrieval_mode = mode
        self._retriever.set_retrieval_mode(mode)

    @property
    def retrieval_mode(self) -> str:
        return self._retrieval_mode

    @property
    def retrieval_fetch_k(self) -> int | None:
        return self._retriever.retrieval_fetch_k

    def fetch_k(self, k: int) -> int:
        return self._retriever.fetch_k(k)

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
        mode = self._retrieval_mode
        # A keyword arm needs no embedding at all: skip query vectors so it also
        # works on a deployment with no embedder and its receipt reports none.
        vectors = (
            {}
            if mode == "keyword"
            else await self._query_vectors(query, scope, search_scopes, binding)
        )

        per_kb_limit = self.fetch_k(k)

        async def _retrieve_target(target, search_scope):
            if mode == "keyword":
                key = ""
            elif search_scope.vector_index_ref is not None:
                profile = self._retriever._validate_query_binding(search_scope, binding)
                key = self._vector_group_key(profile)
            else:
                key = ""
            hits = await self._retriever.retrieve(
                query,
                search_scope,
                binding,
                per_kb_limit,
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
        if mode == "vector":
            fingerprints = {
                search_scope.embedding_fingerprint.fingerprint()
                for search_scope in search_scopes
                if search_scope.embedding_fingerprint is not None
            }
            same_profile = len(fingerprints) == 1 and all(
                search_scope.embedding_fingerprint is not None
                for search_scope in search_scopes
            )
            all_candidates = self._merge_vector(per_kb, same_profile=same_profile)
        elif (
            len(search_scopes) == 1
            and search_scopes[0].keyword_profile == CONTEXTUAL_KEYWORD_PROFILE
        ):
            # These ranks already describe one index. Applying the cross-KB
            # lexical score here can overwrite exact cosine and fusion ranks.
            all_candidates = next(iter(per_kb.values()))
        else:
            all_candidates = self._merge_all(query, per_kb)
        if mode == "fusion_rerank":
            # Only the explicit rerank arm reranks the merged pool; ``fusion``
            # must stay plain RRF so the ablation measures what it claims.
            if self._reranker is None or not any(
                item.role == ModelRole.RERANKER for item in binding.roles
            ):
                raise ModelCapabilityMissing(ModelRole.RERANKER.value)
            role_binding = binding.require_role(ModelRole.RERANKER)
            if all_candidates:
                ranked = await self._reranker.rank(query, all_candidates, role_binding)
                all_candidates = _validated_rerank(
                    all_candidates, ranked, source="federated",
                    preserve_ties=self.retrieval_fetch_k is not None,
                )
        elif mode == "auto" and self._reranker is not None and all_candidates and any(
            item.role == ModelRole.RERANKER for item in binding.roles
        ):
            role_binding = binding.require_role(ModelRole.RERANKER)
            ranked = await self._reranker.rank(query, all_candidates, role_binding)
            all_candidates = _validated_rerank(
                all_candidates, ranked, source="federated",
                preserve_ties=self.retrieval_fetch_k is not None,
            )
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
        if self._retrieval_mode == "vector":
            same_profile = self._shared_vector_profile(per_kb, binding)
            candidates = self._merge_vector(per_kb, same_profile=same_profile)
        else:
            candidates = self._merge_all(query, per_kb)
        # Follow the deployment's arm: only ``fusion_rerank`` reranks the merged
        # pool, and it must actually do so rather than degrade.
        if self._retrieval_mode == "fusion_rerank":
            if self._reranker is None or not any(
                role.role == ModelRole.RERANKER for role in binding.roles
            ):
                raise ModelCapabilityMissing(ModelRole.RERANKER.value)
            role_binding = binding.require_role(ModelRole.RERANKER)
            if candidates:
                ranked = await self._reranker.rank(query, candidates, role_binding)
                candidates = _validated_rerank(
                    candidates, ranked, source="federated",
                    preserve_ties=self.retrieval_fetch_k is not None,
                )
        elif (
            self._retrieval_mode == "auto"
            and self._reranker is not None
            and candidates
            and any(role.role == ModelRole.RERANKER for role in binding.roles)
        ):
            ranked = await self._reranker.rank(
                query, candidates, binding.require_role(ModelRole.RERANKER)
            )
            candidates = _validated_rerank(
                candidates, ranked, source="federated",
                preserve_ties=self.retrieval_fetch_k is not None,
            )
        return candidates[:k]

    @staticmethod
    def _shared_vector_profile(
        per_kb: dict[str, list[Hit]], binding: InferenceBinding
    ) -> bool:
        non_empty = [hits for hits in per_kb.values() if hits]
        if len(non_empty) <= 1:
            return True
        by_target = {
            (candidate.kb_id, candidate.version_id): candidate.fingerprint
            for candidate in binding.candidate_embedders
        }
        fingerprints: set[str] = set()
        for hits in non_empty:
            for hit in hits:
                fingerprint = by_target.get((hit.kb_id, hit.version_id))
                if fingerprint is None:
                    return False
                fingerprints.add(fingerprint)
        return len(fingerprints) == 1

    def _merge_vector(
        self, per_kb: dict[str, list[Hit]], *, same_profile: bool
    ) -> list[Hit]:
        if any(hit.kb_id != kb_id for kb_id, hits in per_kb.items() for hit in hits):
            raise ValueError("retriever returned a different knowledge base")
        ranked: list[tuple[float, int, int, Hit]] = []
        for kb_position, (_kb_id, hits) in enumerate(per_kb.items()):
            for position, hit in enumerate(hits):
                rank = hit.channel_ranks.get("dense")
                if type(rank) is not int or rank <= 0:
                    rank = position + 1
                if same_profile:
                    dense_score = float(hit.channel_scores.get("dense", hit.score))
                    if not math.isfinite(dense_score):
                        raise ValueError("vector retriever returned a non-finite score")
                    score = dense_score
                else:
                    score = 1.0 / (_RRF_K + rank)
                ranked.append(
                    (score, rank, kb_position, hit.model_copy(update={"score": score}))
                )
        ranked.sort(key=lambda row: (-row[0], row[1], row[2], row[3].chunk_id))
        return self.deduplicate_preserving_sources([row[3] for row in ranked])

    def _merge_all(self, query: str, per_kb: dict[str, list[Hit]]) -> list[Hit]:
        if any(hit.kb_id != kb_id for kb_id, hits in per_kb.items() for hit in hits):
            raise ValueError("retriever returned a different knowledge base")
        if self._retrieval_mode == "vector":
            return self._merge_vector(per_kb, same_profile=len(per_kb) <= 1)
        if self.retrieval_fetch_k is not None:
            return self._merge_expanded(query, per_kb)
        terms = _merge_terms(query)
        rows = [
            (kb_position, position, hit, terms & _merge_terms(hit.text))
            for kb_position, (kb_id, hits) in enumerate(per_kb.items())
            for position, hit in enumerate(hits)
        ]
        if not terms:
            # No usable query terms: keep the hits themselves (row[2]); row[3]
            # is the matched-term set, and passing it here would hand bare sets
            # to the deduplicator.
            return self.deduplicate_preserving_sources([row[2] for row in rows])
        # One document-frequency table over every candidate KB, so the result
        # is the same textual metric for all of them.
        weights = _idf_weights([covered for *_prefix, covered in rows], terms)
        total = sum(weights.values()) or 1.0
        ranked: list[tuple[float, int, int, Hit]] = []
        for kb_position, position, hit, covered in rows:
            score = sum(weights[term] for term in covered) / total
            ranked.append(
                (score, position, kb_position, hit.model_copy(update={"score": score}))
            )
        ranked.sort(key=lambda row: (-row[0], row[1], row[2], row[3].chunk_id))
        return self.deduplicate_preserving_sources([row[3] for row in ranked])

    def _merge_expanded(self, query: str, per_kb: dict[str, list[Hit]]) -> list[Hit]:
        """A common text/rank score with a bounded repeat-KB ranking penalty.

        Raw per-index BM25/cosine values never cross KB boundaries. Channel
        ranks are comparable ordinal signals, not semantic relevance claims.
        The repeat penalty keeps several useful sources in the final pool
        without reserving slots for candidates that ranked poorly overall.
        """
        terms = _merge_terms(query)
        rows = [
            (position, hit, terms & _merge_terms(hit.text))
            for kb_id in sorted(per_kb)
            for position, hit in enumerate(per_kb[kb_id])
        ]
        weights = _idf_weights([covered for _, _, covered in rows], terms)
        total = sum(weights.values()) or 1.0
        ranked: list[tuple[float, int, Hit]] = []
        for position, hit, covered in rows:
            lexical = sum(weights[term] for term in covered) / total
            ranks = [
                hit.channel_ranks[channel]
                for channel in ("keyword", "dense")
                if channel in hit.retrieval_sources
                and type(hit.channel_ranks.get(channel)) is int
                and hit.channel_ranks[channel] > 0
            ]
            reciprocal = (
                sum((_RRF_K + 1) / (_RRF_K + rank) for rank in ranks) / 2
                if ranks else (_RRF_K + 1) / (_RRF_K + position + 1) / 2
            )
            score = 0.75 * lexical + 0.25 * reciprocal
            ranked.append((score, position, hit.model_copy(update={"score": score})))
        ranked.sort(key=lambda row: (-row[0], row[1], row[2].kb_id, row[2].chunk_id))
        unique = self.deduplicate_preserving_sources([row[2] for row in ranked])
        by_identity = {
            (hit.kb_id, hit.version_id, hit.chunk_id): position
            for _, position, hit in ranked
        }
        counts: dict[str, int] = {}
        diversified: list[tuple[float, int, Hit]] = []
        for hit in unique:
            count = counts.get(hit.kb_id, 0)
            counts[hit.kb_id] = count + 1
            # Each KB's base scores are already descending, so this monotone
            # penalty is equivalent to greedy selection without an O(n²) scan.
            diversified.append((
                hit.score / (1 + 0.25 * count),
                by_identity[(hit.kb_id, hit.version_id, hit.chunk_id)],
                hit,
            ))
        diversified.sort(key=lambda row: (-row[0], row[1], row[2].kb_id, row[2].chunk_id))
        return [row[2] for row in diversified]

    def deduplicate_preserving_sources(self, hits: list[Hit]) -> list[Hit]:
        return self._retriever.deduplicate(hits)
