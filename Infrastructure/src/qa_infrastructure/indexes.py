"""Version-pinned keyword index; dense indexing remains a P3 capability."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import unicodedata
from collections import Counter
from pathlib import Path

from qa_contracts.answers import Hit
from qa_contracts.errors import FeatureNotImplemented, NotFound, PermissionDenied
from qa_contracts.knowledge import Chunk, SearchScope
from qa_contracts.models import EmbeddingProfile
from qa_contracts.operations import AccessScope
from qa_contracts.ports import RevisionEvidenceReader, VectorIndexBatch
from qa_contracts.retrieval_text import (
    CONTEXTUAL_KEYWORD_PROFILE,
    indexed_passages,
    passage_search_text,
)
from qa_contracts.selection import PinnedKBTarget, ResolvedScope

# Keep hyphenated identifiers whole (e.g. ERR-404) while deriving adjacent
# Han bigrams without depending on a runtime dictionary or model.
_TERM = re.compile(r"[㐀-鿿]+|[a-z0-9_]+(?:[-./][a-z0-9_]+)*", re.I)
_REF = re.compile(r"[0-9a-f]{64}\Z")
_MISSING = object()


class ChineseTokenizer:
    def tokenize(self, text: str) -> list[str]:
        normalized = unicodedata.normalize("NFKC", text).casefold()
        tokens: list[str] = []
        for match in _TERM.finditer(normalized):
            word = match.group()
            if "㐀" <= word[0] <= "鿿":
                tokens.extend(word)
                tokens.extend(word[i : i + 2] for i in range(len(word) - 1))
            else:
                tokens.append(word)
        return tokens


class BM25Index:
    """Content-addressed immutable index, scoped to exactly one KB snapshot.

    A root stores sealed JSON files that another process can open by index_ref;
    without a root, the same implementation is an isolated in-memory fake.
    ``build`` is the frozen KeywordIndexWriter port and ``search`` is the
    KeywordReader port. No SQLite, HTTP, or model runtime is imported.
    """

    def __init__(
        self, root: Path | None = None, *, tokenizer: ChineseTokenizer | None = None
    ) -> None:
        self._root = root
        self._memory: dict[str, bytes] = {}
        self._tokenizer = tokenizer or ChineseTokenizer()

    async def build(self, chunks: list[Chunk], profile: str) -> str:
        if not profile:
            raise ValueError("keyword profile must not be empty")
        if not chunks:
            # The frozen writer port supplies no KB/version apart from Chunk.
            # A shared empty index could masquerade as any published snapshot.
            raise ValueError("empty keyword index cannot be pinned to a KB/version")
        identities = {(chunk.kb_id, chunk.version_id) for chunk in chunks}
        if len(identities) > 1:
            raise ValueError("one keyword index must contain one KB and version")
        if len({chunk.chunk_id for chunk in chunks}) != len(chunks):
            raise ValueError("duplicate chunk IDs in keyword index")
        passages = indexed_passages(chunks) if profile == CONTEXTUAL_KEYWORD_PROFILE else chunks
        payload = {
            "kb_id": chunks[0].kb_id,
            "version_id": chunks[0].version_id,
            "profile": profile,
            "chunks": [chunk.model_dump(mode="json") for chunk in passages],
        }
        return self._store_payload(payload)

    async def build_empty(self, kb_id: str, version_id: str, profile: str) -> str:
        """Seal an empty index with explicit, immutable KB/version identity."""
        if not all(
            isinstance(value, str) and 1 <= len(value) <= 256
            for value in (kb_id, version_id)
        ) or not isinstance(profile, str) or not profile:
            raise ValueError("empty keyword index requires a KB, version and profile")
        return self._store_payload(
            {"kb_id": kb_id, "version_id": version_id, "profile": profile, "chunks": []}
        )

    def _store_payload(self, payload: dict[str, object]) -> str:
        encoded = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        ref = hashlib.sha256(encoded).hexdigest()
        if self._root is None:
            self._memory[ref] = encoded
        else:
            self._root.mkdir(parents=True, exist_ok=True)
            target = self._root / f"{ref}.json"
            if target.exists():
                if target.read_bytes() != encoded:
                    raise ValueError("keyword index is corrupt")
            else:
                fd, staging = tempfile.mkstemp(prefix=".keyword-", dir=self._root)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(encoded)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(staging, target)
                finally:
                    if os.path.exists(staging):
                        os.unlink(staging)
        return ref

    async def search(self, query: str, scope: SearchScope, k: int) -> list[Hit]:
        if k < 1:
            raise ValueError("top_k must be positive")
        if not isinstance(scope, SearchScope):
            raise FeatureNotImplemented("infrastructure.indexes.bm25.search")
        if not _REF.fullmatch(scope.index_ref):
            raise ValueError("invalid keyword index reference")
        if self._root is None:
            if scope.index_ref not in self._memory:
                raise NotFound("keyword index")
            encoded = self._memory[scope.index_ref]
        else:
            try:
                encoded = (self._root / f"{scope.index_ref}.json").read_bytes()
            except FileNotFoundError as exc:
                raise NotFound("keyword index") from exc
        if hashlib.sha256(encoded).hexdigest() != scope.index_ref:
            raise ValueError("keyword index is corrupt")
        payload = json.loads(encoded)
        if payload["profile"] != scope.keyword_profile or (
            payload["kb_id"],
            payload["version_id"],
        ) != (scope.kb_id, scope.version_id):
            raise ValueError("keyword index does not match the pinned search scope")
        chunks = [Chunk.model_validate(row) for row in payload["chunks"]]
        if not chunks:
            return []
        normalized_query = unicodedata.normalize("NFKC", query).casefold()
        # A single shared Han character (e.g. 的) must not make an unrelated
        # multi-character query match. Keep unigrams only for one-character runs.
        terms: set[str] = set()
        for match in _TERM.finditer(normalized_query):
            word = match.group()
            if "㐀" <= word[0] <= "鿿" and len(word) > 1:
                terms.update(word[i : i + 2] for i in range(len(word) - 1))
            else:
                terms.add(word)
        if not terms:
            return []
        if scope.keyword_profile == CONTEXTUAL_KEYWORD_PROFILE:
            texts = [passage_search_text(chunk) for chunk in chunks]
        else:
            texts = [chunk.text for chunk in chunks]
        counts = [Counter(self._tokenizer.tokenize(text)) for text in texts]
        lengths = [sum(row.values()) for row in counts]
        avg_length = sum(lengths) / len(chunks) or 1.0
        document_frequency = Counter(term for row in counts for term in row)
        matches: list[tuple[float, Chunk]] = []
        for chunk, row, length in zip(chunks, counts, lengths, strict=True):
            score = 0.0
            for term in terms & row.keys():
                frequency = row[term]
                idf = math.log1p(
                    (len(chunks) - document_frequency[term] + 0.5)
                    / (document_frequency[term] + 0.5)
                )
                score += (
                    idf
                    * (frequency * 2.2)
                    / (frequency + 1.2 * (0.25 + 0.75 * length / avg_length))
                )
            if score > 0:
                matches.append((score, chunk))
        matches.sort(key=lambda pair: (-pair[0], pair[1].ordinal, pair[1].chunk_id))
        return [
            Hit(
                kb_id=chunk.kb_id,
                version_id=chunk.version_id,
                revision_id=chunk.revision_id,
                chunk_id=chunk.chunk_id,
                content_hash=chunk.content_hash,
                text=chunk.text,
                score=score,
                locator=chunk.locator,
            )
            for score, chunk in matches[:k]
        ]


class DenseIndex:
    """Content-addressed exact cosine index over one immutable snapshot."""

    #: Parsed payloads keyed by content-addressed ref. An entry is immutable by
    #: construction (the ref *is* the SHA-256 of the bytes), so reuse cannot leak
    #: across versions; authorization and provenance are still re-checked per call.
    _MAX_CACHED = 4

    def __init__(
        self, root: Path | None = None, *, numpy_enabled: bool = True, disk_cache: bool = False,
    ) -> None:
        self._root = root
        self._numpy = numpy_enabled
        self._disk_cache = disk_cache
        self._cache_lock = threading.Lock()
        self._matrices: dict[str, object] = {}
        self._memory: dict[str, bytes] = {}
        self._cache: dict[str, dict[str, object]] = {}
        self.cache_hits = 0
        self.cache_misses = 0

    async def build(self, batch: VectorIndexBatch) -> str:
        if not isinstance(batch, VectorIndexBatch):
            raise TypeError("dense index build requires a validated VectorIndexBatch")
        profile = batch.profile
        rows = batch.rows
        fingerprint = profile.fingerprint()
        if len({(row.kb_id, row.version_id) for row in rows}) != 1:
            raise ValueError("one dense index must contain a single KB and version")
        seen: set[tuple[str, str]] = set()
        normalized: list[dict[str, object]] = []
        for row in rows:
            if len(row.vector) != profile.dimension or any(
                not math.isfinite(value) for value in row.vector
            ):
                raise ValueError("dense vector does not match its frozen profile dimension")
            key = (row.chunk_id, row.revision_id)
            if key in seen:
                raise ValueError("duplicate chunk revision in dense index")
            seen.add(key)
            vector = self._normalize(row.vector) if profile.normalized else row.vector
            normalized.append(
                {
                    "kb_id": row.kb_id,
                    "version_id": row.version_id,
                    "vector": vector,
                    "chunk_id": row.chunk_id,
                    "revision_id": row.revision_id,
                    "content_hash": row.content_hash,
                }
            )
        payload = {
            "kb_id": rows[0].kb_id,
            "version_id": rows[0].version_id,
            "profile": profile.model_dump(mode="json"),
            "fingerprint": fingerprint,
            "rows": normalized,
        }
        return self._store_payload(payload)

    async def search(self, vector: list[float], scope: SearchScope, k: int) -> list[Hit]:
        if k < 1:
            raise ValueError("top_k must be positive")
        if not isinstance(scope, SearchScope) or scope.vector_index_ref is None:
            raise ValueError("dense search requires a vector-pinned SearchScope")
        raise FeatureNotImplemented(
            "dense search requires per-request authorized chunk evidence port"
        )

    async def search_authorized(
        self,
        vector: list[float],
        scope: SearchScope,
        k: int,
        *,
        resolved_scope: ResolvedScope,
        access: AccessScope,
        evidence_reader: RevisionEvidenceReader,
    ) -> list[Hit]:
        """Hydrate ranked rows only through the caller's pinned evidence grant."""
        if k < 1:
            raise ValueError("top_k must be positive")
        if not isinstance(scope, SearchScope) or scope.vector_index_ref is None:
            raise ValueError("dense search requires a vector-pinned SearchScope")
        if not isinstance(resolved_scope, ResolvedScope) or not isinstance(access, AccessScope):
            raise PermissionDenied("retrieve knowledge base")
        if scope.kb_id not in access.kb_ids:
            raise PermissionDenied("retrieve knowledge base")
        expected = [PinnedKBTarget(kb_id=scope.kb_id, version_id=scope.version_id)]
        if resolved_scope.targets != expected:
            raise ValueError("dense evidence scope must match its single pinned snapshot")
        if not hasattr(evidence_reader, "load_chunks"):
            raise FeatureNotImplemented("authorized revision evidence reader")

        # Scoring scans every row of the pinned index; run it off the event loop
        # so concurrent HTTP requests and SSE polling stay responsive.
        ranked = await asyncio.to_thread(self._ranked_rows, vector, scope, k)
        chunk_ids = [row[2] for row in ranked]
        chunks = await evidence_reader.load_chunks(chunk_ids, resolved_scope, access)
        by_id = {chunk.chunk_id: chunk for chunk in chunks}
        if len(chunks) != len(by_id) or set(by_id) != set(chunk_ids):
            raise ValueError("evidence reader returned a different dense chunk set")

        hits: list[Hit] = []
        for kb_id, version_id, chunk_id, revision_id, content_hash, score in ranked:
            chunk = by_id[chunk_id]
            if (
                chunk.kb_id != kb_id
                or chunk.version_id != version_id
                or chunk.revision_id != revision_id
                or chunk.content_hash != content_hash
                or hashlib.sha256(chunk.text.encode("utf-8")).hexdigest() != content_hash
            ):
                raise ValueError("dense row does not match authorized immutable chunk provenance")
            hits.append(
                Hit(
                    kb_id=chunk.kb_id,
                    version_id=chunk.version_id,
                    revision_id=chunk.revision_id,
                    chunk_id=chunk.chunk_id,
                    content_hash=chunk.content_hash,
                    text=chunk.text,
                    score=score,
                    locator=chunk.locator,
                )
            )
        return hits

    def cosine_search(
        self, vector: list[float], scope: SearchScope, k: int
    ) -> list[tuple[str, str, str, str, float]]:
        return [
            (kb_id, version_id, chunk_id, revision_id, score)
            for kb_id, version_id, chunk_id, revision_id, _, score
            in self._ranked_rows(vector, scope, k)
        ]

    def _ranked_rows(
        self, vector: list[float], scope: SearchScope, k: int
    ) -> list[tuple[str, str, str, str, str, float]]:
        if k < 1:
            raise ValueError("top_k must be positive")
        if not isinstance(scope, SearchScope) or scope.vector_index_ref is None:
            raise ValueError("dense search requires a vector-pinned SearchScope")
        payload = self._load_payload(scope.vector_index_ref)
        profile = EmbeddingProfile.model_validate(payload["profile"])
        if payload["fingerprint"] != profile.fingerprint() or (
            payload["kb_id"], payload["version_id"]
        ) != (scope.kb_id, scope.version_id):
            raise ValueError("dense index does not match pinned vector snapshot")
        if scope.embedding_fingerprint is None or (
            scope.embedding_fingerprint.fingerprint() != profile.fingerprint()
        ):
            raise ValueError("dense index embedding profile differs from pinned scope")
        if len(vector) != profile.dimension or any(not math.isfinite(value) for value in vector):
            raise ValueError("query vector does not match the pinned profile dimension")
        query = self._normalize(vector) if profile.normalized else vector
        rows = payload["rows"]
        candidates = range(len(rows))
        if self._numpy and rows:
            from .dense_matrix import dense_candidates, matrix_for

            ref = scope.vector_index_ref
            with self._cache_lock:
                matrix = self._matrices.get(ref, _MISSING)
            if matrix is _MISSING:
                built = matrix_for(
                    rows, ref, self._root if self._disk_cache else None
                )
                with self._cache_lock:
                    matrix = self._matrices.get(ref, _MISSING)
                    if matrix is _MISSING:
                        while len(self._matrices) >= self._MAX_CACHED:
                            self._matrices.pop(next(iter(self._matrices)), None)
                        self._matrices[ref] = built
                        matrix = built
            if matrix is not None:
                candidates = dense_candidates(matrix, query, k)
        scored: list[tuple[float, int, dict[str, object]]] = []
        for ordinal in candidates:
            row = rows[ordinal]
            score = sum(a * b for a, b in zip(query, row["vector"], strict=True))
            scored.append((score, ordinal, row))
        scored.sort(key=lambda item: (-item[0], item[1], item[2]["chunk_id"]))
        return [
            (
                row["kb_id"], row["version_id"], row["chunk_id"], row["revision_id"],
                row["content_hash"], score,
            )
            for score, _, row in scored[:k]
        ]

    @staticmethod
    def _normalize(vector: list[float]) -> list[float]:
        if not vector or any(not math.isfinite(value) for value in vector):
            raise ValueError("vector must contain finite values")
        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0:
            raise ValueError("zero vectors cannot be normalized")
        return [value / norm for value in vector]

    def _store_payload(self, payload: dict[str, object]) -> str:
        encoded = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        ref = hashlib.sha256(encoded).hexdigest()
        if self._root is None:
            with self._cache_lock:
                self._memory[ref] = encoded
            return ref
        self._root.mkdir(parents=True, exist_ok=True)
        target = self._root / f"{ref}.json"
        if target.exists():
            if target.read_bytes() != encoded:
                raise ValueError("dense index content-address collision")
            return ref
        fd, staging = tempfile.mkstemp(prefix=".dense-", dir=self._root)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staging, target)
        finally:
            if os.path.exists(staging):
                os.unlink(staging)
        return ref

    def _load_payload(self, ref: str) -> dict[str, object]:
        if not _REF.fullmatch(ref):
            raise ValueError("invalid dense index reference")
        with self._cache_lock:
            cached = self._cache.get(ref)
            if cached is not None:
                self.cache_hits += 1
                return cached
        encoded = self._read_encoded(ref)
        # The first read of a ref verifies its content hash; the cache key is
        # that verified hash, so later hits need not re-hash the whole payload.
        if hashlib.sha256(encoded).hexdigest() != ref:
            raise ValueError("dense index content hash mismatch")
        payload = json.loads(encoded)
        if not isinstance(payload, dict):
            raise ValueError("dense index payload is not an object")
        with self._cache_lock:
            cached = self._cache.get(ref)
            if cached is not None:
                self.cache_hits += 1
                return cached
            self.cache_misses += 1
            while len(self._cache) >= self._MAX_CACHED:
                self._cache.pop(next(iter(self._cache)), None)
            self._cache[ref] = payload
            return payload

    def _read_encoded(self, ref: str) -> bytes:
        if self._root is None:
            with self._cache_lock:
                try:
                    return self._memory[ref]
                except KeyError as exc:
                    raise NotFound("dense index") from exc
        try:
            return (self._root / f"{ref}.json").read_bytes()
        except FileNotFoundError as exc:
            raise NotFound("dense index") from exc


class EmbeddingCache:
    """In-memory deterministic cache; deployments may inject a persistent adapter later."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = root
        self._memory: dict[str, bytes] = {}

    async def get_many(self, keys: list[str]) -> dict[str, list[float]]:
        if len(set(keys)) != len(keys):
            raise ValueError("embedding cache keys must be unique")
        result: dict[str, list[float]] = {}
        for key in keys:
            encoded = self._read(key)
            if encoded is None:
                continue
            try:
                vector = json.loads(encoded)
            except json.JSONDecodeError as exc:
                raise ValueError("embedding cache entry is corrupt") from exc
            if not isinstance(vector, list) or any(
                not isinstance(value, (int, float)) or not math.isfinite(value)
                for value in vector
            ):
                raise ValueError("embedding cache entry is not a finite vector")
            result[key] = [float(value) for value in vector]
        return result

    async def put_many(self, items: dict[str, list[float]]) -> None:
        encoded: dict[str, bytes] = {}
        for key, vector in items.items():
            if not key or not vector or any(not math.isfinite(value) for value in vector):
                raise ValueError("embedding cache requires keys and finite non-empty vectors")
            encoded[key] = json.dumps(
                vector, separators=(",", ":"), allow_nan=False
            ).encode("ascii")
        for key, value in encoded.items():
            self._write(key, value)

    def _read(self, key: str) -> bytes | None:
        if self._root is None:
            return self._memory.get(key)
        path = self._root / f"{hashlib.sha256(key.encode()).hexdigest()}.json"
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    def _write(self, key: str, encoded: bytes) -> None:
        if self._root is None:
            self._memory[key] = encoded
            return
        self._root.mkdir(parents=True, exist_ok=True)
        target = self._root / f"{hashlib.sha256(key.encode()).hexdigest()}.json"
        fd, staging = tempfile.mkstemp(prefix=".embedding-", dir=self._root)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staging, target)
        finally:
            if os.path.exists(staging):
                os.unlink(staging)
