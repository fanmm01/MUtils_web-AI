"""Provider-independent evidence policy and citation provenance checks."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable

from qa_contracts.answers import (
    Citation,
    CitationCheckResult,
    CitationDetail,
    CitationMetadata,
    DraftSentence,
    EvidenceDecision,
    Hit,
    PinnedAnswerCall,
    PinnedSearchCall,
    SourceEvidence,
    ValidationIssue,
)
from qa_contracts.errors import FeatureNotImplemented, PermissionDenied
from qa_contracts.knowledge import Chunk
from qa_contracts.models import ModelRole, RoleBinding
from qa_contracts.operations import AccessScope
from qa_contracts.ports import RevisionEvidenceReader
from qa_contracts.selection import ResolvedScope

from .facts import FactIssue, critical_fact_issues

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
#: Words that carry no topic. Overlapping on them says nothing about whether the
#: evidence answers the question ("如何申请…" vs "若需正式申请…").
_FUNCTION_WORDS = frozenset(
    {
        "如何", "怎么", "怎样", "什么", "哪些", "哪个", "为何", "是否", "可以", "能否",
        "需要", "应该", "请问", "一下", "我们", "你们", "他们", "这个", "那个", "以及",
        "或者", "但是", "因为", "所以", "如果", "若需", "正式", "进行", "使用", "通过",
        "关于", "对于", "并且", "而且", "还是", "就是", "不要", "不能", "没有", "方面",
        "相关", "具体", "一般", "通常", "注意", "事项",

        # English question/function words: they carry no topic either.
        "how", "many", "much", "what", "which", "who", "whom", "whose", "when",
        "where", "why", "whether", "is", "are", "was", "were", "be", "been",
        "do", "does", "did", "can", "could", "should", "would", "will", "shall",
        "may", "might", "must", "the", "a", "an", "of", "to", "in", "on", "for",
        "with", "and", "or", "but", "if", "then", "than", "that", "this",
        "these", "those", "it", "its", "i", "you", "we", "they", "please",
    }
)
#: Quantifiers and bare measure words: "一本" wedges a 4-gram apart without
#: carrying meaning, so they must be stripped before n-grams are built.
_QUANTIFIERS = frozenset(
    {
        "一本", "一个", "一些", "一种", "一份", "一次", "一位", "一台", "一条", "一张",
        "一本本", "几个", "哪些个", "多少", "若干", "每个", "各个", "整个", "某",
    }
)


def _han_runs(text: str) -> list[str]:
    return [match.group() for match in re.finditer(r"[㐀-鿿]+", text.casefold())]


def _strip_noise(text: str) -> str:
    """Remove function words and quantifiers, leaving topical Han runs."""
    cleaned = text.casefold()
    for word in sorted(_QUANTIFIERS | _FUNCTION_WORDS, key=len, reverse=True):
        cleaned = cleaned.replace(word, " ")
    return cleaned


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
        """Han bigrams (single characters for one-character runs) plus words.

        Bigrams are tolerant of rewording and omission; they are only used for
        *lexical* recall. Sufficiency is decided by :meth:`_topical_coverage`.
        """
        terms: set[str] = set()
        for match in re.finditer(
            r"[㐀-鿿]+|[a-zA-Z0-9_]+(?:[-./][a-zA-Z0-9_]+)*", text.casefold()
        ):
            token = match.group()
            if "㐀" <= token[0] <= "鿿":
                if len(token) == 1:
                    terms.add(token)
                else:
                    terms.update(
                        token[index : index + 2] for index in range(len(token) - 1)
                    )
            else:
                terms.add(token)
        return terms

    @staticmethod
    def _topical_terms(text: str) -> set[str]:
        """Bigrams of Han runs plus whole Latin/number words, noise stripped.

        A single shared verb such as 申请 must not count, so function words are
        removed before the bigrams are built rather than filtered afterwards.
        Non-Han words are topical whole tokens (``database``), never bigrams.
        """
        terms: set[str] = set()
        cleaned = _strip_noise(text)
        # Han runs are split into bigrams; Latin words stay whole words. Mixing
        # the two (bigramming "connections" into "c/nect/s") destroys the term.
        for run in _han_runs(cleaned):
            if len(run) == 1:
                terms.add(run)
            else:
                terms.update(run[index : index + 2] for index in range(len(run) - 1))
        for match in re.finditer(r"[a-z0-9_]+(?:[-./][a-z0-9_]+)*", cleaned):
            token = match.group()
            if token not in _FUNCTION_WORDS and len(token) > 1:
                terms.add(token)
        return terms

    @staticmethod
    def _focus_terms(question: str) -> set[str]:
        """The thing a trailing question word asks *about*; it must be covered.

        "重启服务前需要注意什么" asks for cautions, so 注意 is mandatory: sharing
        only 重启服务 does not answer it. Only the head immediately before the
        question word is required; earlier context is covered by the ratio rule.
        """
        match = re.search(r"(?:什么|哪些|多少|吗|呢)\s*[？?]?\s*$", question)
        if match is None:
            return set()
        # Use the raw text: function words such as 注意 are exactly the focus and
        # are removed from topical terms, so stripping first would lose them.
        head = re.sub(r"[是的了有]\s*$", "", question[: match.start()].strip())
        runs = _han_runs(head.casefold())
        if not runs:
            return set()
        last = runs[-1]
        if len(last) < 2:
            return set()
        return {last[-2:]}

    async def _sufficiency(
        self, hits: list[Hit], question: str
    ) -> tuple[bool, str]:
        """Decide whether the evidence covers the question's topic.

        Two signals on *topic* terms (question/quantifier noise removed):

        * a phrase-level match (shared 3-gram) proves the same subject;
        * otherwise a large share of the topic bigrams must appear, so one
          incidental shared word in a long question is not enough.

        Rewording and omission are fine: 护照申请 and 一本中国护照 share 护照 and
        the higher bigram share, but 若需正式申请… shares only 申请.
        """
        question_terms = self._topical_terms(question)
        if not question_terms:
            return False, "empty_question"
        evidence_terms: set[str] = set()
        phrase_terms: set[str] = set()
        for hit in hits:
            evidence_terms |= self._topical_terms(hit.text)
            phrase_terms |= self._phrases(hit.text)
        covered = question_terms & evidence_terms
        if not covered:
            return False, "insufficient_keyword_overlap"
        focus = self._focus_terms(question)
        if focus and not any(
            term in hit.text for term in focus for hit in hits
        ):
            return False, "question_focus_not_covered"
        # A shared long phrase is decisive even for a short question.
        share = len(covered) / len(question_terms)
        required = max(0.5, self._minimum_overlap)
        if share < required:
            return False, "insufficient_keyword_overlap"
        return True, "retrieved_evidence"

    @staticmethod
    def _phrases(text: str) -> set[str]:
        """Trigrams of the noise-stripped Han runs: a real shared subject phrase."""
        phrases: set[str] = set()
        for run in _han_runs(_strip_noise(text)):
            if len(run) >= 3:
                phrases.update(
                    run[index : index + 3] for index in range(len(run) - 2)
                )
        return phrases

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
        sufficient, reason = await self._sufficiency(hits, question)
        if not sufficient:
            return EvidenceDecision(sufficient=False, reason=reason)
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

    async def prepare_sources(
        self,
        hits: list[Hit],
        call: PinnedAnswerCall,
        evidence: RevisionEvidenceReader,
        *,
        on_quarantined: Callable[[Hit, str], None] | None = None,
        candidate_limit: int | None = None,
    ) -> list[SourceEvidence]:
        """Read trusted candidates in input order, isolating only injection text.

        Every supplied hit is checked before any candidate is quarantined. Hash,
        scope, revision and metadata failures propagate even for unsafe text.
        The optional synchronous callback records per-call isolation decisions;
        no mutable quarantine state is shared by concurrent answers.
        """
        if not hits:
            return []
        call.request.assert_scope_authorized(call.resolved_scope)
        if any(hit.kb_id not in call.request.access.kb_ids for hit in hits):
            raise PermissionDenied("read retrieval evidence")
        origins: dict[str, str] = {}
        load_neighbors = getattr(evidence, "load_markdown_neighbors", None)
        if candidate_limit is not None and callable(load_neighbors):
            anchors = [hit for hit in hits[:3] if not self._contains_prompt_injection(hit.text)]
            neighbors = await load_neighbors(anchors, call.resolved_scope, call.request.access)
            original_ids = {hit.chunk_id for hit in hits}
            expanded = []
            for hit in hits:
                expanded.append(hit)
                for chunk in neighbors.get(hit.chunk_id, []):
                    if (chunk.kb_id, chunk.version_id, chunk.revision_id) != (
                        hit.kb_id, hit.version_id, hit.revision_id,
                    ):
                        raise PermissionDenied("read evidence outside the anchor revision")
                    if chunk.chunk_id in original_ids or chunk.chunk_id in origins:
                        continue
                    origins[chunk.chunk_id] = hit.chunk_id
                    expanded.append(Hit(
                        kb_id=chunk.kb_id, version_id=chunk.version_id,
                        revision_id=chunk.revision_id, chunk_id=chunk.chunk_id,
                        content_hash=chunk.content_hash, text=chunk.text,
                        locator=chunk.locator, score=hit.score,
                    ))
            hits = expanded[:candidate_limit]
        ids = [hit.chunk_id for hit in hits]
        chunks, citations, metadata = await self._organized_provenance(ids, call, evidence)
        by_id = {chunk.chunk_id: chunk for chunk in chunks}
        for hit in hits:
            self._match_hit_to_chunk(hit, by_id[hit.chunk_id], call.resolved_scope)
        sources = []
        for hit in hits:
            if self._contains_prompt_injection(by_id[hit.chunk_id].text):
                if on_quarantined is not None:
                    on_quarantined(hit, "prompt_injection_detected")
                continue
            labels = metadata[hit.chunk_id]
            sources.append(
                SourceEvidence(
                    evidence_id=hit.chunk_id,
                    ref=len(sources) + 1,
                    citation=citations[hit.chunk_id],
                    kb_name=labels.kb_name,
                    document_title=labels.document_title,
                    expanded_from_chunk_id=origins.get(hit.chunk_id),
                    retrieval_score=hit.score if hit.chunk_id not in origins else None,
                    retrieval_sources=hit.retrieval_sources,
                    channel_scores=hit.channel_scores,
                )
            )
        return sources

    async def _organized_provenance(
        self,
        chunk_ids: list[str],
        call: PinnedAnswerCall,
        evidence: RevisionEvidenceReader,
    ) -> tuple[list[Chunk], dict[str, Citation], dict[str, CitationMetadata]]:
        """The organized path treats missing/corrupt provenance as execution failure."""
        self._validate_reader(evidence)
        if not hasattr(evidence, "load_citation_metadata"):
            raise FeatureNotImplemented("authorized citation metadata reader")
        call.request.assert_scope_authorized(call.resolved_scope)
        if len(chunk_ids) != len(set(chunk_ids)):
            raise ValueError("organized evidence contains duplicate chunk IDs")
        loaded = await evidence.load_chunks(chunk_ids, call.resolved_scope, call.request.access)
        by_id = {chunk.chunk_id: chunk for chunk in loaded}
        if len(loaded) != len(by_id) or set(by_id) != set(chunk_ids):
            raise ValueError("evidence reader returned a different chunk set")
        # Reader storage order must not change model candidate numbering.
        chunks = [by_id[chunk_id] for chunk_id in chunk_ids]
        citations: dict[str, Citation] = {}
        metadata: dict[str, CitationMetadata] = {}
        for chunk in chunks:
            if chunk.kb_id not in call.request.access.kb_ids or not any(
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
            labels = await evidence.load_citation_metadata(
                chunk.revision_id, call.resolved_scope, call.request.access
            )
            if labels.revision_id != chunk.revision_id:
                raise ValueError("citation metadata reader returned a different revision")
            if labels.revision_digest != revision.digest():
                raise ValueError("citation metadata digest does not match the pinned revision")
            metadata[chunk.chunk_id] = labels
            citations[chunk.chunk_id] = Citation(
                citation_id=chunk.chunk_id,
                chunk_id=chunk.chunk_id,
                kb_id=chunk.kb_id,
                version_id=chunk.version_id,
                revision_id=chunk.revision_id,
                revision_digest=revision.digest(),
                quote=chunk.text,
                locator=chunk.locator,
                content_hash=chunk.content_hash,
                detail_path=f"/v1/answers/{call.generation.answer_id}/citations/{chunk.chunk_id}",
            )
        return chunks, citations, metadata

    async def validate_organized(
        self,
        sentence: DraftSentence,
        call: PinnedAnswerCall,
        binding: RoleBinding,
        evidence: RevisionEvidenceReader,
        *,
        question: str | None = None,
    ) -> CitationCheckResult:
        """Validate mapped real chunk IDs and return only observable content facts.

        Short model refs must already have been resolved in the caller's frozen
        candidate map. This method never guesses a citation identity, repairs
        provenance errors, or calls a second judge after a content mismatch.
        """
        if not sentence.text.strip() or not sentence.citation_ids:
            return CitationCheckResult(
                supported=False,
                reason="missing_citation_ids",
                issues=[
                    ValidationIssue(
                        issue_id=f"{sentence.sentence_id}:evidence",
                        point_id=sentence.sentence_id,
                        reason_code="missing_citation_ids",
                        message="整理要点必须包含非空文本和已选择的来源引用。",
                        field_path="citation_ids" if not sentence.citation_ids else "text",
                        offending_text=sentence.text,
                        evidence_refs=sentence.citation_ids,
                    )
                ],
            )
        if binding.role != ModelRole.SUPPORT_CHECKER:
            raise ValueError("claim validation requires the support-checker role")
        chunks, citations, _ = await self._organized_provenance(
            sentence.citation_ids, call, evidence
        )
        unsafe = next(
            (chunk for chunk in chunks if self._contains_prompt_injection(chunk.text)), None
        )
        if unsafe is not None:
            facts = [
                FactIssue(
                    "prompt_injection_detected",
                    "所引候选包含提示注入文本，不能作为整理依据。",
                    sentence.text,
                    None,
                    unsafe.chunk_id,
                    unsafe.text,
                )
            ]
        else:
            facts = critical_fact_issues(sentence.text, chunks)
        if facts:
            issues = [
                ValidationIssue(
                    issue_id=f"{sentence.sentence_id}:{index}",
                    point_id=sentence.sentence_id,
                    reason_code=fact.reason_code,
                    message=fact.message,
                    field_path="text",
                    offending_text=sentence.text,
                    actual=fact.actual,
                    required=fact.required,
                    evidence_refs=[fact.evidence_ref],
                    evidence_quote=fact.evidence_quote,
                )
                for index, fact in enumerate(facts, start=1)
            ]
            return CitationCheckResult(supported=False, reason=issues[0].reason_code, issues=issues)
        organized = getattr(self._support_checker, "check_organized", None)
        if callable(organized):
            supported = await organized(
                sentence.text, chunks, binding, call,
                **({"question": question} if question is not None else {}),
            )
        else:
            # Injectable legacy/test checkers remain usable, but the same hard
            # fact rules above always precede their result.
            supported = await self._support_checker.check(sentence.text, chunks, binding)
        if supported is not True:
            return CitationCheckResult(
                supported=False,
                reason="claim_not_supported",
                issues=[
                    ValidationIssue(
                        issue_id=f"{sentence.sentence_id}:support",
                        point_id=sentence.sentence_id,
                        reason_code="claim_not_supported",
                        message="所引证据不能确认支持该断言，请依原文改写或明确放弃。",
                        field_path="text",
                        offending_text=sentence.text,
                        actual=sentence.text,
                        evidence_refs=sentence.citation_ids,
                        evidence_quote="\n\n".join(chunk.text for chunk in chunks),
                    )
                ],
            )
        return CitationCheckResult(
            supported=True,
            reason="supported_by_cited_evidence",
            verified_citations=[citations[chunk_id] for chunk_id in sentence.citation_ids],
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
