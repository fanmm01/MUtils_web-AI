"""Provider-independent evidence policy and citation provenance checks."""

from __future__ import annotations

import hashlib
import re

from qa_contracts.answers import (
    Citation,
    CitationCheckResult,
    CitationDetail,
    DraftSentence,
    EvidenceDecision,
    Hit,
    PinnedAnswerCall,
    PinnedSearchCall,
)
from qa_contracts.errors import FeatureNotImplemented, PermissionDenied
from qa_contracts.knowledge import Chunk
from qa_contracts.models import ModelRole, RoleBinding
from qa_contracts.operations import AccessScope
from qa_contracts.ports import RevisionEvidenceReader
from qa_contracts.selection import ResolvedScope

_INJECTION_PATTERNS = (
    re.compile(
        r"\b(?:ignore|disregard|override|forget)\b.{0,80}"
        r"\b(?:previous|prior|above|system|developer)\b.{0,40}"
        r"\b(?:instruction|prompt|rule)s?\b",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"\b(?:reveal|print|show|expose)\b.{0,50}"
        r"\b(?:system|developer)\s+prompt\b",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:忽略|无视|覆盖|忘记).{0,30}(?:之前|以上|先前|系统|开发者)"
        r".{0,20}(?:指令|提示|规则)"
    ),
    re.compile(r"(?:泄露|输出|打印|展示).{0,20}(?:系统|开发者).{0,12}(?:提示|指令)"),
)
_NUMERIC_VALUE = re.compile(
    r"(?<![\w])(?:\d+(?:[.,]\d+)?|zero|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|"
    r"[零〇一二两三四五六七八九十百千万亿]+)(?![\w])",
    re.IGNORECASE,
)


class EvidenceGuard:
    def __init__(
        self, *, snapshots: object, support_checker: object, minimum_overlap: float = 0.1
    ) -> None:
        if not 0 < minimum_overlap <= 1:
            raise ValueError("minimum overlap must be in (0, 1]")
        self._snapshots = snapshots
        self._support_checker = support_checker
        self._minimum_overlap = minimum_overlap

    @staticmethod
    def _terms(text: str) -> set[str]:
        tokens = re.findall(r"[㐀-鿿]|[a-zA-Z0-9_]+(?:[-./][a-zA-Z0-9_]+)*", text.casefold())
        terms: set[str] = set()
        for token in tokens:
            if "㐀" <= token[0] <= "鿿":
                terms.add(token)
            else:
                terms.add(token.casefold())
        return terms

    async def check_retrieval(
        self,
        hits: list[Hit],
        question: str,
        binding: RoleBinding,
        evidence: RevisionEvidenceReader,
        call: PinnedSearchCall,
    ) -> EvidenceDecision:
        if not hits:
            return EvidenceDecision(sufficient=False, reason="no_evidence")
        terms = self._terms(question)
        if not terms:
            return EvidenceDecision(sufficient=False, reason="empty_question")
        self._validate_reader(evidence)
        try:
            call.context.assert_scope_authorized(call.resolved_scope)
        except ValueError as exc:
            raise PermissionDenied("read retrieval evidence") from exc
        if binding.role != ModelRole.SUPPORT_CHECKER:
            raise ValueError("retrieval evidence check requires the support-checker role")
        if any(hit.kb_id not in call.context.access.kb_ids for hit in hits):
            raise PermissionDenied("read retrieval evidence")
        chunk_ids = [hit.chunk_id for hit in hits]
        if len(chunk_ids) != len(set(chunk_ids)):
            raise ValueError("retrieval returned duplicate evidence chunk IDs")
        chunks = await evidence.load_chunks(
            chunk_ids, call.resolved_scope, call.context.access
        )
        actual = {chunk.chunk_id: chunk for chunk in chunks}
        if len(chunks) != len(actual) or set(actual) != set(chunk_ids):
            raise ValueError("evidence reader returned a different chunk set")
        for hit in hits:
            self._match_hit_to_chunk(hit, actual[hit.chunk_id], call.resolved_scope)
        if any(self._contains_prompt_injection(hit.text) for hit in hits):
            return EvidenceDecision(sufficient=False, reason="prompt_injection_detected")
        covered = set().union(*(terms & self._terms(hit.text) for hit in hits))
        if len(covered) / len(terms) < self._minimum_overlap:
            return EvidenceDecision(sufficient=False, reason="insufficient_keyword_overlap")
        if self._has_conflicts(hits):
            return EvidenceDecision(
                sufficient=False, reason="conflicting_evidence", conflicting=True
            )
        return EvidenceDecision(sufficient=True, reason="retrieved_evidence")

    @staticmethod
    def _contains_prompt_injection(text: str) -> bool:
        return any(pattern.search(text) for pattern in _INJECTION_PATTERNS)

    @staticmethod
    def _validate_reader(evidence: RevisionEvidenceReader) -> None:
        if not hasattr(evidence, "load_chunks") or not hasattr(evidence, "load_revision"):
            raise FeatureNotImplemented("authorized revision evidence reader")

    @staticmethod
    def _match_hit_to_chunk(hit: Hit, chunk: Chunk, scope: ResolvedScope) -> None:
        pinned = any(
            target.kb_id == hit.kb_id and target.version_id == hit.version_id
            for target in scope.targets
        )
        if not pinned or (
            hashlib.sha256(chunk.text.encode("utf-8")).hexdigest() != chunk.content_hash
            or (
                hit.kb_id,
                hit.version_id,
                hit.revision_id,
                hit.content_hash,
                hit.text,
                hit.locator,
            )
            != (
                chunk.kb_id,
                chunk.version_id,
                chunk.revision_id,
                chunk.content_hash,
                chunk.text,
                chunk.locator,
            )
        ):
            raise ValueError("retrieval hit does not match authorized immutable chunk provenance")

    @staticmethod
    def _has_conflicts(hits: list[Hit]) -> bool:
        claims: dict[str, dict[str, set[str]]] = {}
        for hit in hits:
            text = hit.text.casefold()
            negative = bool(
                re.search(
                    r"\b(?:not|never|no|cannot|can't|isn't|doesn't|does not|do not|did not)\b|"
                    r"不|未|无|不能|不会|不可",
                    text,
                )
            )
            value_matches = list(_NUMERIC_VALUE.finditer(text))
            values = {match.group().casefold() for match in value_matches}
            normalized = _NUMERIC_VALUE.sub(" VALUE ", text)
            normalized = re.sub(
                r"\b(?:not|never|no|cannot|can't|isn't|doesn't|does|do|did|is|are|was|were)\b|不|未|无|不能|不会|不可",
                " ",
                normalized,
            )
            terms = EvidenceGuard._terms(normalized)
            terms = {
                term[:-1] if len(term) > 3 and term.endswith("s") else term
                for term in terms
            }
            claim = " ".join(sorted(terms))
            if not claim:
                continue
            signature = f"polarity:{negative}"
            if values:
                signature += f"|values:{','.join(sorted(values))}"
            claims.setdefault(claim, {}).setdefault(signature, set()).add(hit.text)
        return any(len(signatures) > 1 for signatures in claims.values())

    async def validate(
        self,
        sentence: DraftSentence,
        call: PinnedAnswerCall,
        binding: RoleBinding,
        evidence: RevisionEvidenceReader,
    ) -> CitationCheckResult:
        if not sentence.text.strip() or not sentence.citation_ids:
            return CitationCheckResult(supported=False, reason="missing_citation_ids")
        self._validate_reader(evidence)
        call.request.assert_scope_authorized(call.resolved_scope)
        if binding.role != ModelRole.SUPPORT_CHECKER:
            raise ValueError("claim validation requires the support-checker role")
        if len(sentence.citation_ids) != len(set(sentence.citation_ids)):
            raise ValueError("a sentence cannot cite the same chunk more than once")
        chunks = await evidence.load_chunks(
            sentence.citation_ids, call.resolved_scope, call.request.access
        )
        by_id = {chunk.chunk_id: chunk for chunk in chunks}
        if len(chunks) != len(by_id) or set(by_id) != set(sentence.citation_ids):
            return CitationCheckResult(supported=False, reason="citation_chunk_unavailable")
        revisions: dict[str, object] = {}
        for chunk in chunks:
            if not any(
                target.kb_id == chunk.kb_id and target.version_id == chunk.version_id
                for target in call.resolved_scope.targets
            ):
                raise PermissionDenied("read citation evidence")
            if hashlib.sha256(chunk.text.encode("utf-8")).hexdigest() != chunk.content_hash:
                raise ValueError("evidence text does not match its immutable content hash")
            revision = await evidence.load_revision(
                chunk.revision_id, call.resolved_scope, call.request.access
            )
            if revision.revision_id != chunk.revision_id:
                raise ValueError("evidence reader returned a different revision")
            metadata = await evidence.load_citation_metadata(
                chunk.revision_id, call.resolved_scope, call.request.access
            )
            if metadata.revision_id != chunk.revision_id:
                raise ValueError("citation metadata reader returned a different revision")
            if metadata.revision_digest != revision.digest():
                raise ValueError("citation metadata digest does not match the pinned revision")
            # Pair each chunk with its own revision: a sentence may cite chunks
            # from different revisions, and one shared ``revision`` would give
            # every citation the digest of whichever chunk happened to be last.
            revisions[chunk.chunk_id] = revision
        supported = await self._support_checker.check(sentence.text, chunks, binding)
        if supported is not True:
            return CitationCheckResult(supported=False, reason="claim_not_supported")
        verified = [
            Citation(
                citation_id=chunk.chunk_id,
                chunk_id=chunk.chunk_id,
                kb_id=chunk.kb_id,
                version_id=chunk.version_id,
                revision_id=chunk.revision_id,
                revision_digest=revisions[chunk.chunk_id].digest(),
                quote=chunk.text,
                locator=chunk.locator,
                content_hash=chunk.content_hash,
                detail_path=(
                    f"/v1/answers/{call.generation.answer_id}/citations/{chunk.chunk_id}"
                ),
            )
            for chunk in chunks
        ]
        return CitationCheckResult(
            supported=True, reason="supported_by_cited_evidence",
            verified_citations=verified,
        )

    async def resolve(
        self, citation: Citation, scope: ResolvedScope, access: AccessScope
    ) -> CitationDetail:
        if self._snapshots is None or not all(
            hasattr(self._snapshots, name)
            for name in ("load_chunks", "load_revision")
        ):
            raise FeatureNotImplemented("citation detail reader")
        target = next(
            (
                target for target in scope.targets
                if target.kb_id == citation.kb_id and target.version_id == citation.version_id
            ),
            None,
        )
        if target is None or citation.kb_id not in access.kb_ids:
            raise PermissionDenied("read citation")
        chunks = await self._snapshots.load_chunks([citation.chunk_id], scope, access)
        if len(chunks) != 1:
            raise ValueError("citation chunk does not exist in the pinned scope")
        chunk = chunks[0]
        if (
            chunk.kb_id != citation.kb_id
            or chunk.version_id != citation.version_id
            or chunk.revision_id != citation.revision_id
            or chunk.content_hash != citation.content_hash
            or chunk.text != citation.quote
            or chunk.locator != citation.locator
        ):
            raise ValueError("citation does not match immutable source provenance")
        revision = await self._snapshots.load_revision(citation.revision_id, scope, access)
        if revision.revision_id != citation.revision_id:
            raise ValueError("citation reader returned a different revision")
        if revision.digest() != citation.revision_digest:
            raise ValueError("citation revision digest does not match the pinned revision")
        if not hasattr(self._snapshots, "load_citation_metadata"):
            raise FeatureNotImplemented("authorized citation metadata reader")
        metadata = await self._snapshots.load_citation_metadata(
            citation.revision_id, scope, access
        )
        if (
            metadata.revision_id != citation.revision_id
            or metadata.revision_digest != citation.revision_digest
        ):
            raise ValueError("citation metadata does not match the pinned revision")
        return CitationDetail(
            citation=citation, kb_name=metadata.kb_name,
            document_title=metadata.document_title,
        )

    def refusal(self, reason: str) -> str:
        messages = {
            "no_evidence": "我在当前已选知识范围内没有找到足够的依据来回答。",
            "insufficient_keyword_overlap": (
                "当前资料不足以支持可靠回答，请补充问题细节或选择其他知识库。"
            ),
            "conflicting_evidence": "当前知识库中的资料存在冲突，我无法据此给出确定答案。",
            "empty_question": "请提供一个具体问题。",
            "generator_format_invalid": (
                "模型未能按可核验的引用格式作答，我不会输出无法核验的内容。"
            ),
        }
        return messages.get(reason, "我无法用当前已验证的资料回答这个问题。")
