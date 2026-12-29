"""Bounded question checks and exact-source recovery for organized answers."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from qa_contracts.answers import SourceEvidence

from .calculation import Calculation, arithmetic_kind, derive_calculation
from .facts import normalized_clause

_ROMAN = re.compile(r"(?<![A-Za-z])[ivxIVX]+(?:\s*[-–—]\s*[ivxIVX]+){2,}(?![A-Za-z])")
_NUMBER = re.compile(r"(?<![A-Za-z0-9])\d+(?:[:.]\d+)?(?![A-Za-z0-9])")
_ORDER = re.compile(r"顺序|次序|先后|依次|先.{0,20}再")
_SEQUENCE = re.compile(r"→.*→|先.*(?:再|然后)|依次.*[、，,].*[、，,]")
_UNITS = (
    r"(?:个工作日|工作日|个小时|小时|分钟|秒|天|日|周|个月|年|千米|公里|毫米|厘米|分米|米"
    r"|毫升|升|毫克|千克|公斤|克|吨|万元|元|件|个|次|页)"
)
_CHANGE_AMOUNT = re.compile(r"(?:增加|减少|相差|差)(?:了|要|有)?(?:多少|几)")
_CHANGE_VALUE = re.compile(r"(?:差|增|减)[\s：:]*\d+|(?:增加|减少)\s*\d+")
_CONDITION = re.compile(r"只有|仅当|若|如果|除非|且|才可|前必须")
_MULTIPLE = re.compile(r"[？?].+|[，,][^，,]*(?:多少|什么|几点|几楼|哪)|分别|和.{1,8}是什么")
_CN_NUM = r"[零〇一二两三四五六七八九十百千万亿半]+"
_PRICE_QUESTION = re.compile(r"价格|费用|票价|多少钱|收费|单价|成本|预算")
_PRICE_ANSWER = re.compile(
    r"元|块|角|分钱|¥|￥|美元|欧元|免费|收费|价格|费用|票价|单价|成本|预算"
)
_ENTITY_ATTR = re.compile(
    r"^(?:(?P<entity>.{2,})的\s*(?P<attr>[^？?，,。；;]{1,24}?)"
    r"|(?P<entity_nod>.{2,}?)\s*(?P<attr_nod>"
    r"价格|票价|费用|收费|单价|成本|预算|开放时间|营业时间|有效期|时间|"
    r"地址|位置|面积|重量|质量|长度|宽度|高度|海拔|距离|容量|容积|体积|电话|联系方式|热线|编号))\s*"
    r"(?:分别是多少|分别是什么|是多少|是什么|为多少|有几[个项种条次天楼层]?|"
    r"是多久|有多久|多久|在哪[里儿]?|为哪[个些]?|是哪[个些]?|有哪些)"
    r"(?:[米升天次个元楼层岁度]|平方米|立方米|工作日|小时|分钟|公里|千米|千克|公斤|万元)?\s*[？?]?\s*$"
)
_ATTR_DOMAIN_PATTERNS = (
    (re.compile(r"价格|费用|票价|收费|单价|成本|预算"), _PRICE_ANSWER),
    (
        re.compile(r"时间|多久|期限|有效期|时长|工期|周期"),
        re.compile(
            r"\d\s*[:：]\s*\d|工作日|小时|分钟|秒|天|日|周|个月|年|时间|期限|有效|时长|工期|周期"
        ),
    ),
    (
        re.compile(r"地址|位置|地点|在哪"),
        re.compile(r"位于|地址|位置|地点|坐落|[楼层室厅馆区街路号]"),
    ),
    (re.compile(r"面积"), re.compile(r"平方米|平米|㎡|公顷|亩|面积")),
    (re.compile(r"重量|质量"), re.compile(r"毫克|千克|公斤|克|吨|重量|重\s*\d")),
    (
        re.compile(r"长度|宽度|高度|海拔|距离"),
        re.compile(r"毫米|厘米|分米|千米|公里|米|海拔|高度|长度|宽度|距离"),
    ),
    (re.compile(r"容量|容积|体积"), re.compile(r"毫升|升|立方米|容量|容积|体积")),
    (
        re.compile(r"申请材料|所需材料|提交材料"),
        re.compile(r"申请需要|材料|证件|身份证|提交|携带|提供"),
    ),
    (
        re.compile(r"电话|联系方式|热线"),
        re.compile(r"电话|热线|联系|\d{3,4}-\d{7,8}|1[3-9]\d{9}"),
    ),
)
_MISSING_SLOT = {
    "采购价格": rf"采购价|售价|价格|(?:\d|{_CN_NUM})\s*元",
    "购买价格": rf"购买价|售价|价格|(?:\d|{_CN_NUM})\s*元",
    "海拔": r"海拔|高度",
    "多少个": rf"(?:\d|{_CN_NUM})\s*个",
}
_CONFLICT_PREDICATE = re.compile(
    r"是|为|达到|共计|合计|共|计|有|需要|需|增加|减少|扣|限|最多|最少|不超过|不少于|等于|：|:"
    r"|\b(?:is|was|are|were|costs?|takes?|equals?)\b",
    re.IGNORECASE,
)
_CONFLICT_QUALIFIER_PREFIX = re.compile(
    r"(?:第|(?:仓库|方案|阶段|批次|设备|水箱|窗口|机柜|线路|通道|类别|档位|型号|等级|"
    r"组|项|表|图|区|馆|厅|室|栋|座|班|批)\s*|"
    r"(?:item|step|phase|tier|level|stage|group|part|chapter|section|row|table|plan|option|"
    r"type|grade|class|no\.?|#|fy|year)\s*)$",
    re.IGNORECASE,
)
_CONFLICT_QUALIFIER_SUFFIX = re.compile(
    r"^(?:年|月|季度?|期|号|楼|层|章|节|条|款|项|步|组|批|版|代)"
)
_CONFLICT_YEAR = re.compile(r"^(?:19|20)\d{2}$")
_CONFLICT_YEAR_UNIT = re.compile(
    r"^\s*(?:万元|元|美元|欧元|日元|%|％|天|日|个|次|件|人|升|米|kg|mb|gb|ms|km)",
    re.IGNORECASE,
)
_NON_ANSWERS = re.compile(r"未明确|未说明|无法判断|没有提到|未提供|缺少依据|仅描述|只说明|无法确认")
_POLICY_OR_HOW_QUESTION = re.compile(
    r"如何|怎么|优惠|适用|哪些人群|政策|规则|办法|打几折|折扣"
)
_ENTITY_PREFIX_NOISE = re.compile(
    r"^(?:请问|按原文[，,]?\s*|根据原文[，,]?\s*|这[个台座项条份本栋套家位辆]?|该|此|本|那[个台座项条份本栋套家位辆]?)"
)
_CONFLICT_CLAUSE_SPLIT = re.compile(r"(?<!\d)[，,;；](?!\d{3}(?:\D|$))")


@dataclass(frozen=True)
class DirectEvidence:
    source: SourceEvidence
    text: str


__all__ = [
    "Calculation",
    "DirectEvidence",
    "arithmetic_kind",
    "clearly_unresponsive",
    "conflicting_sources",
    "default_port_evidence",
    "derive_calculation",
    "direct_evidence",
    "faq_evidence",
    "question_facets",
    "source_answers",
]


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
    if _PRICE_QUESTION.search(question) and not _PRICE_ANSWER.search(text):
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
    if "几楼" in question and not re.search(rf"(?:{_CN_NUM}|\d+)[楼层]", text):
        return False
    if re.search(r"多少|多久|几[米升天次]", question):
        if not (
            _NUMBER.search(text)
            or re.search(rf"{_CN_NUM}\s*{_UNITS}", text)
            or (_PRICE_QUESTION.search(question) and "免费" in text)
        ):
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


def _asked_attribute_covered(question: str, text: str, heading: str = "") -> bool:
    match = _ENTITY_ATTR.match(question.strip())
    if match is None:
        return True
    raw_entity = match.group("entity") or match.group("entity_nod") or ""
    raw_attr = match.group("attr") or match.group("attr_nod") or ""
    entity = _ENTITY_PREFIX_NOISE.sub("", raw_entity.strip()).strip()
    haystack = f"{heading} {text}" if heading else text
    norm_haystack = _normalized(haystack)
    generic = {"什么", "多少", "可以", "是否", "哪些", "需要", "一般", "通常", "具体"}
    if entity:
        entity_han_tokens: set[str] = set()
        for part in entity.split("的"):
            for run in re.findall(r"[㐀-鿿]+", _normalized(part)):
                if len(run) == 1:
                    entity_han_tokens.add(run)
                else:
                    entity_han_tokens.update(run[idx : idx + 2] for idx in range(len(run) - 1))
        entity_han_tokens -= generic
        if entity_han_tokens and not all(tok in norm_haystack for tok in entity_han_tokens):
            return False
        has_han = bool(re.search(r"[㐀-鿿]", entity))
        latin_stop = (
            {"is", "are", "the", "of", "for", "to", "in", "on"}
            if has_han
            else {"is", "are", "the", "of", "for", "to", "in", "on", "a", "an"}
        )
        entity_latin = {
            token
            for token in re.findall(r"[a-z0-9][a-z0-9.-]*", entity.casefold())
            if token not in latin_stop
        }
        if entity_latin:
            haystack_latin = set(re.findall(r"[a-z0-9][a-z0-9.-]*", haystack.casefold()))
            if not (entity_latin <= haystack_latin):
                return False

    attr = raw_attr.strip()
    norm_attr = _normalized(attr)
    if not norm_attr:
        return True
    norm_text = _normalized(text)
    for key_pattern, value_pattern in _ATTR_DOMAIN_PATTERNS:
        if key_pattern.search(norm_attr) and value_pattern.search(text):
            return True
    han_runs = re.findall(r"[㐀-鿿]+", norm_attr)
    han_tokens: set[str] = set()
    for run in han_runs:
        if len(run) == 1:
            han_tokens.add(run)
        else:
            han_tokens.update(run[idx : idx + 2] for idx in range(len(run) - 1))
    han_tokens -= generic
    if han_tokens:
        return any(token in norm_text for token in han_tokens)
    latin_tokens = {
        token
        for token in re.findall(r"[a-z][a-z0-9.-]+", attr.casefold())
        if token not in {"is", "are", "the", "of", "for", "to", "in", "on"}
    }
    if latin_tokens:
        text_latin = set(re.findall(r"[a-z][a-z0-9.-]+", text.casefold()))
        return bool(latin_tokens & text_latin)
    return True


def _direct_slot(question: str, text: str, heading: str = "") -> bool:
    if not _asked_attribute_covered(question, text, heading=heading):
        return False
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
    if _POLICY_OR_HOW_QUESTION.search(question):
        return None
    if arithmetic_kind(question, sources):
        return None
    candidates = {
        normalized_clause(text): DirectEvidence(source, text)
        for source in reversed(sources)
        for text in _lines(source)
        if 3 <= len(text) <= 280
        and source_answers(question, text, source)
        and _direct_slot(question, text, heading=_heading(source))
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


def _is_markdown_table_row(line: str) -> bool:
    return line.startswith("|") or line.count("|") >= 2 or " | " in line


def _is_conflict_qualifier(line: str, match: re.Match[str]) -> bool:
    token = match.group()
    before = line[: match.start()]
    after = line[match.end() :]
    if _CONFLICT_YEAR.match(token) and (
        after.startswith("年") or not _CONFLICT_YEAR_UNIT.match(after)
    ):
        return True
    if _CONFLICT_QUALIFIER_PREFIX.search(before):
        return True
    if _CONFLICT_QUALIFIER_SUFFIX.match(after):
        return True
    if after.startswith("日") and re.search(r"月\s*$", before):
        return True
    if not before.strip() and re.match(r"^\s*[.、)）]", after):
        return True
    if before.rstrip().endswith(("(", "（")) and re.match(r"^\s*[)）]", after):
        return True
    return False


def _asserted_number_matches(
    line: str, matches: list[re.Match[str]]
) -> list[re.Match[str]]:
    if len(matches) <= 1:
        return matches
    boundaries = [0]
    for sep in _CONFLICT_CLAUSE_SPLIT.finditer(line):
        boundaries.append(sep.end())
    boundaries.append(len(line))

    asserted: list[re.Match[str]] = []
    for start, end in zip(boundaries, boundaries[1:], strict=False):
        clause_matches = [m for m in matches if start <= m.start() < end]
        if not clause_matches:
            continue
        first_pred = None
        for pred in _CONFLICT_PREDICATE.finditer(line, start, end):
            if pred.end() <= clause_matches[-1].start():
                first_pred = pred
                break
        clause_candidates = (
            [m for m in clause_matches if m.start() >= first_pred.end()]
            if first_pred is not None
            else clause_matches
        )
        asserted.extend(m for m in clause_candidates if not _is_conflict_qualifier(line, m))
    if asserted:
        return asserted
    non_qual = [m for m in matches if not _is_conflict_qualifier(line, m)]
    return non_qual or matches


def conflicting_sources(question: str, sources: list[SourceEvidence]) -> bool:
    claims: dict[str, set[str]] = {}
    for source in sources:
        for line in _lines(source):
            if _is_markdown_table_row(line) or not _same_topic(question, line, source):
                continue
            # Compare only a shared literal proposition with identical subject/
            # qualifier prefixes mapping to different asserted values, or a
            # conflicting open/closed state for the same named subject.
            matches = list(_NUMBER.finditer(line))
            if matches:
                asserted = _asserted_number_matches(line, matches)
                parts: list[str] = []
                cursor = 0
                for match in asserted:
                    parts.append(line[cursor : match.start()])
                    parts.append("?")
                    cursor = match.end()
                parts.append(line[cursor:])
                key = _normalized("".join(parts))
                values = [match.group() for match in asserted]
                claims.setdefault(key, set()).add("|".join(values))
            state = re.search(r"(?:开始|起)(开放|关闭)", line)
            if state:
                key = _normalized(line[: state.start(1)] + "?" + line[state.end(1) :])
                claims.setdefault(key, set()).add(state.group(1))
    return any(len(values) > 1 for values in claims.values())
