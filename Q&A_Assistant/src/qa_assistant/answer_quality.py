"""Bounded question checks and exact-source recovery for organized answers."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from qa_contracts.answers import SourceEvidence

from .facts import normalized_clause

_ROMAN = re.compile(r"(?<![A-Za-z])[ivxIVX]+(?:\s*[-–—]\s*[ivxIVX]+){2,}(?![A-Za-z])")
_INTEGER = re.compile(r"(?<![A-Za-z0-9.])[-+]?\d{1,9}(?![A-Za-z0-9.])")
_NUMBER = re.compile(r"(?<![A-Za-z0-9])\d+(?:[:.]\d+)?(?![A-Za-z0-9])")
_ORDER = re.compile(r"顺序|次序|先后|依次|先.{0,20}再")
_SEQUENCE = re.compile(r"→.*→|先.*(?:再|然后)|依次.*[、，,].*[、，,]")
_UNITS = r"(?:工作日|小时|分钟|秒|天|日|周|米|升|克|千克|元|件|个|次|页)"
_VALUE = re.compile(rf"(?P<number>{_INTEGER.pattern})\s*(?P<unit>{_UNITS})?")
_COMPUTATION = re.compile(r"(?:增加|减少|加上|减去|加|减|高|低)\s*(?:一|1)\s*个")
_CHANGE_AMOUNT = re.compile(r"(?:增加|减少|相差|差)(?:了|要|有)?(?:多少|几)")
_CHANGE_VALUE = re.compile(r"(?:差|增|减)[\s：:]*\d+|(?:增加|减少)\s*\d+")
_ANOTHER_STEP = re.compile(r"(?:再|然后|随后|接着)\s*(?:加|减|升|降|高|低|乘|除)")
_UNSUPPORTED = re.compile(
    r"(?:扩大|增加|减少|缩小|提高|降低)\s*(?:百分之|\d+\s*%)|"
    r"加倍|减半|乘以|除以|求.{0,12}(?:平均值|平方|总和)"
)
_CONDITION = re.compile(r"只有|仅当|若|如果|除非|且|才可|前必须")
_MULTIPLE = re.compile(r"[？?].+|[，,][^，,]*(?:多少|什么|几点|几楼|哪)|分别|和.{1,8}是什么")
_MISSING_SLOT = {
    "采购价格": r"采购价|售价|价格|\d\s*元",
    "购买价格": r"购买价|售价|价格|\d\s*元",
    "海拔": r"海拔|高度",
    "多少个": r"\d\s*个|[一二三四五六七八九十百]+\s*个",
}
_NON_ANSWERS = re.compile(r"未明确|未说明|无法判断|没有提到|未提供|缺少依据|仅描述|只说明|无法确认")


@dataclass(frozen=True)
class DirectEvidence:
    source: SourceEvidence
    text: str


@dataclass(frozen=True)
class Calculation:
    text: str
    sources: tuple[SourceEvidence, ...]


def _normalized(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())


def _lines(source: SourceEvidence) -> list[str]:
    result = []
    for line in source.citation.quote.splitlines():
        line = re.sub(r"^\s*[-*+]\s+", "", line.strip())
        if not line or line.startswith(("#", "```", "~~~")):
            continue
        result.extend(part.strip() for part in re.split(r"(?<=[。！？])", line) if part.strip())
    return result


def _heading(source: SourceEvidence) -> str:
    return (source.citation.locator.heading or "") if source.citation.locator else ""


def faq_evidence(question: str, sources: list[SourceEvidence]) -> DirectEvidence | None:
    """Use a short FAQ answer when the question matches its section heading."""
    def key(value: str) -> str:
        return _normalized(value).rstrip("?？")

    matched: dict[str, DirectEvidence] = {}
    for source in sources:
        heading = re.sub(r"^(?:Q\s*\d+\s*[.、:：)）]\s*|问[：:]\s*)", "", _heading(source),
                         flags=re.IGNORECASE)
        if not heading.endswith(("?", "？")) or key(heading) != key(question):
            continue
        quote = source.citation.quote.strip()
        if quote.startswith("#") or not quote:
            continue
        if len(quote) > 400 or "\n" in quote or key(quote) == key(heading):
            return None
        matched[quote] = DirectEvidence(source, quote)
    return next(iter(matched.values())) if len(matched) == 1 else None


def default_port_evidence(question: str, sources: list[SourceEvidence]) -> DirectEvidence | None:
    """A named service and an explicit default are both required for a port lookup."""
    lookup = re.fullmatch(
        r"([\w. -]{2,60}?)(?:平台服务|服务端|服务)?的?默认(?:使用|监听)?(?:的|哪个)?"
        r"端口(?:号)?(?:是多少|是什么|是哪个)?[？?]?", question.strip(),
    )
    if lookup is None:
        return None
    subject = _normalized(lookup[1].strip())
    if subject in {"平台", "服务", "它", "该系统", "该产品"}:
        return None
    defaults: dict[str, DirectEvidence] = {}
    for source in sources:
        if subject not in _normalized(_heading(source)):
            continue
        for clause in _lines(source):
            if clause.lstrip().startswith("#"):
                continue
            ports = re.finditer(
                r"默认\s*(?:监听|使用)?\s*(?:端口(?:号)?[为是：:\s]*(\d{1,5})(?!\d)"
                r"|(\d{1,5})\s*端口)", clause,
            )
            for match in ports:
                port = match[1] or match[2]
                if 0 < int(port) <= 65535 and len(clause) <= 400:
                    defaults[port] = DirectEvidence(source, clause.strip())
    return next(iter(defaults.values())) if len(defaults) == 1 else None


def _anchor_matches(question: str, value: str) -> bool:
    latin = {
        token for token in re.findall(r"[a-z][a-z0-9.-]+", question.casefold())
        if token not in {
            "what", "when", "where", "who", "which", "how", "the", "does", "can",
            "should", "are", "was", "were", "you", "this", "that", "for", "with",
        }
    }
    value_words = set(re.findall(r"[a-z][a-z0-9.-]+", value.casefold()))
    if latin & value_words:
        return True
    question, value = _normalized(question), _normalized(value)
    for alias in ("申请材料", "所需材料", "提交材料"):
        question = question.replace(alias, "申请需要")
    if "申请需要" in question and "申请需要" in value:
        return True
    generic = {"一个", "什么", "多少", "可以", "是否", "哪些", "需要", "顺序", "资料", "在哪"}
    grams = {
        run[index : index + 2]
        for run in re.findall(r"[㐀-鿿]+", question)
        for index in range(len(run) - 1)
    } - generic
    return len({gram for gram in grams if gram in value}) >= 2


def _same_topic(question: str, quote: str, source: SourceEvidence) -> bool:
    heading = _heading(source)
    # A code block or ordered line can rely on its own, pinned section label.
    return _anchor_matches(question, quote) or (
        bool(heading) and _anchor_matches(question, heading)
    )


def _field_covered(question: str, text: str) -> bool:
    if any(
        ask in question and re.search(pattern, text) is None
        for ask, pattern in _MISSING_SLOT.items()
    ):
        return False
    if "罗马数字" in question and not _ROMAN.search(text):
        return False
    if "编号" in question:
        if not (_NUMBER.search(text) or re.search(r"\b[A-Z]{1,8}-\d+\b", text)):
            return False
        if _CHANGE_AMOUNT.search(question) and not _CHANGE_VALUE.search(text):
            return False
    if re.search(r"几点|什么时候|哪一天", question):
        if not re.search(r"\d\s*[:：]\s*\d|\d\s*月|周[一二三四五六日天]", text):
            return False
    if "几楼" in question and not re.search(r"[一二三四五六七八九十\d]+[楼层]", text):
        return False
    if re.search(r"多少|多久|几[米升天次]", question):
        if not (_NUMBER.search(text) or re.search(rf"[一二三四五六七八九十]+\s*{_UNITS}", text)):
            return False
    return True


def clearly_unresponsive(question: str, text: str) -> bool:
    """Hard failures only. Semantic uncertainty can go to the local checker."""
    if _NON_ANSWERS.search(text) or not _field_covered(question, text):
        return True
    if "编号" in question and re.search(r"每.{0,4}(?:差|增加|减少)", text):
        if _CHANGE_AMOUNT.search(question):
            return False
        return not re.search(r"编号|[A-Za-z]\d\s*=|\b[A-Z]{1,8}-\d+", text)
    return False


def source_answers(question: str, quote: str, source: SourceEvidence) -> bool:
    return _same_topic(question, quote, source) and not clearly_unresponsive(question, quote)


def _direct_slot(question: str, text: str) -> bool:
    if "罗马数字" in question:
        return bool(_ROMAN.search(text))
    if _ORDER.search(question):
        return bool(_SEQUENCE.search(text) or text.count("、") >= 2)
    if "编号" in question:
        return bool(re.search(r"编号|[A-Za-z]\d\s*=|\b[A-Z]{1,8}-\d+", text))
    if re.search(r"条件|前必须|对吗|可以.*吗", question):
        return bool(_CONDITION.search(text) or _NUMBER.search(text))
    return bool(
        re.search(r"是|为|放在|游览|开放|关闭|期限|暂存|最多|位于|\|", text)
        and not re.search(r"每.{0,9}(?:增加|减少)|标准.{0,8}刻度", text)
    )


def direct_evidence(question: str, sources: list[SourceEvidence]) -> DirectEvidence | None:
    if len(question_facets(question)) > 1 or _MULTIPLE.search(question):
        return None
    if arithmetic_kind(question):
        return None
    candidates = {
        normalized_clause(text): DirectEvidence(source, text)
        for source in reversed(sources)
        for text in _lines(source)
        if 3 <= len(text) <= 280
        and source_answers(question, text, source)
        and _direct_slot(question, text)
        and (
            _anchor_matches(question, text)
            or "罗马数字" in question
            or "编号" in question
            or _ORDER.search(question)
        )
    }
    return next(iter(candidates.values())) if len(candidates) == 1 else None


def question_facets(question: str) -> list[str]:
    parts = [part.strip() for part in re.split(r"[，,；;]", question) if part.strip()]
    inquiry = re.compile(r"多少|什么|几点|几楼|哪|怎么|多久|[？?]")
    if len(parts) > 1 and all(inquiry.search(part) for part in parts):
        entrance = re.match(r"(.{2,18}?)从(?:哪个|哪道|哪一)", parts[0])
        if entrance is not None:
            parts[1:] = [
                entrance[1] + part if re.fullmatch(r"在几楼[？?]?", part) else part
                for part in parts[1:]
            ]
        return parts
    joined = re.fullmatch(r"(.{2,28})和(.{2,20})(是什么|分别是什么)[？?]?", question)
    if joined:
        return [joined[1], joined[2] + joined[3]]
    return [question]


def arithmetic_kind(question: str) -> str:
    if _UNSUPPORTED.search(question) or _ANOTHER_STEP.search(question):
        return "unsupported"
    if "编号" in question and _CHANGE_AMOUNT.search(question):
        return ""
    matches = list(_COMPUTATION.finditer(question))
    if len(matches) > 1:
        return "unsupported"
    if not matches:
        return ""
    if re.search(r"多少|什么|几|求", question) is None:
        return "unsupported"
    if re.search(r"^(?:减少|减去|减|低)", matches[0].group()):
        return "subtract"
    return "add"


def _operand(phrase: str) -> tuple[int, str] | None:
    values = list(_VALUE.finditer(phrase))
    if len(values) != 1:
        return None
    return int(values[0]["number"]), values[0]["unit"] or ""


def derive_calculation(question: str, sources: list[SourceEvidence]) -> Calculation | None:
    direction = arithmetic_kind(question)
    if direction not in {"add", "subtract"}:
        return None
    step = _COMPUTATION.search(question)
    assert step is not None
    remainder = re.split(
        r"[,，。？?]|之后|以后|后还|后，|总|具体|还有", question[step.end() :], maxsplit=1
    )[0]
    step_text = _normalized(re.split(r"后|的|时$", remainder.strip(), maxsplit=1)[0])
    if not 1 < len(step_text) <= 24:
        return None
    subject = re.sub(r"^(?:按原文[，,]?\s*|比|把|将)", "", question[:step.start()].strip())
    subject_key = _normalized(subject)
    if step_text == "八度":
        subject_key = re.sub(r"(?:音符|音高|音)$", "", subject_key)

    base_rows: list[tuple[SourceEvidence, int, str]] = []
    step_rows: list[tuple[SourceEvidence, int, str]] = []
    for source in sources:
        for span in re.split(r"[，。；;\n]+", source.citation.quote):
            operand = _operand(span)
            if operand is None:
                continue
            support = next(
                (line for line in source.citation.quote.splitlines() if span in line), span
            )
            is_step = bool(
                re.search(r"每.{0,30}(?:差|增加|减少|减去|增|减)", span)
                or re.search(r"^(?:[㐀-鿿]{0,6})(?:增加|减少|减去)", span.strip())
            )
            if is_step and operand[0] > 0:
                # A comma may separate the named step from its value in the same source.
                if step_text in _normalized(support) and not _CONDITION.search(support):
                    step_rows.append((source, *operand))
            elif (
                (
                    _anchor_matches(subject, span)
                    or (len(subject_key) >= 3 and subject_key in _normalized(support))
                )
                and re.search(r"为|是|=|：|:", span)
                and not _CONDITION.search(support)
            ):
                base_rows.append((source, *operand))

    calculations: dict[tuple[int, int, str], tuple[SourceEvidence, SourceEvidence]] = {}
    for base_source, base, unit in base_rows:
        for step_source, delta, step_unit in step_rows:
            same_chunk = base_source.evidence_id == step_source.evidence_id
            same_section = (
                base_source.citation.kb_id == step_source.citation.kb_id
                and base_source.citation.version_id == step_source.citation.version_id
                and (
                    base_source.expanded_from_chunk_id == step_source.evidence_id
                    or step_source.expanded_from_chunk_id == base_source.evidence_id
                    or (
                        base_source.expanded_from_chunk_id is not None
                        and base_source.expanded_from_chunk_id == step_source.expanded_from_chunk_id
                    )
                )
                and base_source.citation.revision_id == step_source.citation.revision_id
                and bool(_heading(base_source))
                and _heading(base_source) == _heading(step_source)
            )
            if (same_chunk or same_section) and unit == step_unit:
                calculations.setdefault((base, delta, unit), (base_source, step_source))
    if len(calculations) != 1:
        return None
    (base, delta, unit), (base_source, step_source) = next(iter(calculations.items()))
    total = base + delta if direction == "add" else base - delta
    symbol = "+" if direction == "add" else "−"
    cited = (
        (base_source,)
        if base_source.evidence_id == step_source.evidence_id
        else (
            base_source,
            step_source,
        )
    )
    return Calculation(f"{total}{unit}（{base} {symbol} {delta}）", cited)


def conflicting_sources(question: str, sources: list[SourceEvidence]) -> bool:
    claims: dict[str, set[str]] = {}
    for source in sources:
        for line in _lines(source):
            if not _same_topic(question, line, source):
                continue
            # Compare only a shared literal proposition with different values
            # or a conflicting open/closed state for the same named subject.
            values = _NUMBER.findall(line)
            if values:
                key = _normalized(_NUMBER.sub("?", line))
                claims.setdefault(key, set()).add("|".join(values))
            state = re.search(r"(?:开始|起)(开放|关闭)", line)
            if state:
                key = _normalized(line[: state.start(1)] + "?" + line[state.end(1) :])
                claims.setdefault(key, set()).add(state.group(1))
    return any(len(values) > 1 for values in claims.values())
