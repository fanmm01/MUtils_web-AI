"""Conservative, local checks for organized evidence.

These rules detect a few explicit contradictions; token overlap is used only to
align clauses, never to prove support. Complete source clauses may be presented
in another order. Other paraphrases still require an entailment checker.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from difflib import SequenceMatcher

from qa_contracts.knowledge import Chunk

_BULLET = re.compile(r"^\s*(?:(?:[-*]\s+|[•●]\s*|\d+[.)、](?!\d)\s*|[（(]\d+[）)]\s*))+")
_CLAUSE_BREAK = re.compile(r"[，,](?!\d{3}(?:\D|$))")
_DATE = re.compile(
    r"(?<!\d)(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|"
    r"\d{4}年\s*\d{1,2}月(?:\s*\d{1,2}[日号])?)(?!\d)"
)
_UNITS = {
    "个工作日": "working_day",
    "工作日": "working_day",
    "business days": "working_day",
    "business day": "working_day",
    "working days": "working_day",
    "working day": "working_day",
    "日历日": "day",
    "自然日": "day",
    "天": "day",
    "日": "day",
    "days": "day",
    "day": "day",
    "个小时": "hour",
    "小时": "hour",
    "hours": "hour",
    "hour": "hour",
    "分钟": "minute",
    "minutes": "minute",
    "minute": "minute",
    "秒": "second",
    "seconds": "second",
    "second": "second",
    "周": "week",
    "weeks": "week",
    "week": "week",
    "个月": "month",
    "月": "month",
    "months": "month",
    "month": "month",
    "年": "year",
    "years": "year",
    "year": "year",
    "%": "percent",
    "元": "yuan",
    "万元": "ten_thousand_yuan",
    "kg": "kg",
    "千克": "kg",
    "公斤": "kg",
    "克": "gram",
    "g": "gram",
    "公里": "km",
    "km": "km",
    "米": "meter",
    "厘米": "cm",
    "毫米": "mm",
    "gb": "gb",
    "mb": "mb",
    "kb": "kb",
    "毫升": "ml",
    "升": "liter",
    "本": "book",
    "册": "book",
    "人": "person",
    "次": "time",
    "份": "copy",
    "个": "item",
    "项": "item",
    "页": "page",
}
_ENGLISH_NUMBERS = {
    word: str(value)
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen twenty".split()
    )
}
def _unit_regex_part(unit: str) -> str:
    escaped = re.escape(unit)
    if unit[-1].isascii() and unit[-1].isalnum():
        return rf"{escaped}(?![a-z0-9_])"
    return escaped


_NUMBER = r"[+-]?\d+(?:,\d{3})*(?:\.\d+)?"
_UNIT_PATTERN = "|".join(_unit_regex_part(unit) for unit in sorted(_UNITS, key=len, reverse=True))
_QUANTITY = re.compile(
    rf"(?<![a-z0-9_])(?P<value>{_NUMBER}|\b(?:{'|'.join(_ENGLISH_NUMBERS)})\b|"
    rf"[零〇一二两三四五六七八九十百千万]+(?=\s*(?:{_UNIT_PATTERN})))"
    rf"\s*(?P<unit>{_UNIT_PATTERN})?",
    re.IGNORECASE,
)
_NEGATIVE = re.compile(
    r"\b(?:not|never|no|cannot|can't|mustn't|without|isn't|aren't|doesn't|don't|won't)\b|"
    r"不得|禁止|不能|不可|无需|不必|不需要|不允许|不应|未能|没有|不|未",
    re.IGNORECASE,
)
_OBLIGATION = re.compile(r"\b(?:must|shall|required)\b|必须|应当|须要|需要", re.IGNORECASE)
_PERMISSION = re.compile(r"\b(?:may|can|permitted|allowed)\b|可以|允许|可选", re.IGNORECASE)
_QUALIFIERS = (
    (
        "maximum",
        r"(?:不超过|不高于|不多于|至多|最多|上限(?:为)?|\bat most\b|\bno more than\b|<=|≤)\s*$",
    ),
    (
        "minimum",
        r"(?:不少于|不低于|至少|最少|下限(?:为)?|\bat least\b|\bno less than\b|>=|≥)\s*$",
    ),
    ("less", r"(?:少于|低于|小于|\bless than\b|<)\s*$"),
    ("greater", r"(?:超过|高于|大于|\bmore than\b|>)\s*$"),
    ("within", r"(?:\bwithin\b)\s*$"),
    ("approximate", r"(?:大约|约为|约|\babout\b|\bapproximately\b)\s*$"),
)
_CONDITION = re.compile(
    r"(?:仅当|只有|如果|若|假如|倘若|一旦|当|在)[^，,。；;：:\n]{1,60}"
    r"(?:时|后|前|下|内|起|期间)(?=[，,；;：:]|$)|"
    r"(?:仅当|只有|如果|若|假如|倘若|一旦|除非)[^，,。；;：:\n]{1,60}(?=[，,；;：:]|$)|"
    r"除了?[^，,。；;：:\n]{1,60}(?:以外|外)|"
    r"[^，,。；;：:\n]{1,60}除外|"
    r"(?:^|(?<=[，,。；;：:\s]))非(?!常)[^，,。；;：:\n]{1,40}(?=[，,；;：:])|"
    r"[^，,。；;：:\n]{0,40}前提[^，,。；;：:\n]{0,60}(?=[，,；;：:]|$)|"
    r"[^，,。；;：:\n]{1,40}(?:时|后|前)(?=[，,；;：:])|"
    r"[^，,。；;：:\n]{0,40}(?:条件|情形|情况|例外)[^，,。；;：:\n]{0,30}(?=[：:])|"
    r"[^，,。；;：:\n]{1,40}(?<!小)时(?!间|长|效|期|段|刻|代|限|区)[^，,。；;：:\n]{1,30}(?=[：:])|"
    r"(?:仅限|只限|仅适用于|只适用于)[^，,。；;：:\n]{1,60}|"
    r"\b(?:only if|if|unless|provided(?: that)?|excluding|as long as|"
    r"when|after|before|subject to|except)\b"
    r"[^,;.!?:\n]{1,100}",
    re.IGNORECASE,
)
_GOVERNING_INTRO_RE = re.compile(
    r"(?:条件|前提|情形|情况|例外|如下|以下)|"
    r"[^，,。；;：:\n]+(?<!小)时(?!间|长|效|期|段|刻|代|限|区)[^，,：:]+[:：]$"
)
_SCOPE = re.compile(r"\b(?:only|all|some|every|each)\b|仅限|仅|所有|全部|部分|每个|每位", re.I)
_RELATION = re.compile(
    r"(?:反之|否则|然后|因而|因此|但是|但|而|除非)|"
    r"\b(?:otherwise|instead|however|then|therefore|but|except|unless)\b",
    re.I,
)
_SENTENCE_SPLIT = re.compile(r"[。！？!?]+|(?<!\d)\.|\.(?!\d)")
_COLON_SPLIT_CANDIDATE = re.compile(r"：|(?<!\d):|:(?!\d)")
_ALIGNMENT_NOISE = re.compile(
    r"\b(?:the|a|an|is|are|be|to|of|in|for|must|shall|may|can|not|no|never|"
    r"required|allowed|permitted)\b|"
    r"不得|禁止|不能|不可|无需|不必|不需要|不允许|不应|必须|应当|须要|需要|可以|允许|不|未|的|为|是",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FactIssue:
    reason_code: str
    message: str
    actual: str | None
    required: str | None
    evidence_ref: str
    evidence_quote: str


@dataclass(frozen=True)
class _Value:
    value: str
    unit: str
    qualifier: str
    raw: str
    start: int
    end: int


@dataclass(frozen=True)
class _Clause:
    text: str
    context: str
    evidence_ref: str = ""


def normalized_clause(text: str) -> str:
    """Ignore presentation punctuation, retaining operators and numeric separators."""
    text = _BULLET.sub("", unicodedata.normalize("NFKC", text).casefold())
    # A whitespace boundary inside Latin text remains a word boundary. Han PDF
    # line breaks are presentation and may be joined without merging words.
    text = re.sub(r"(?<=[a-z0-9])\s+(?=[a-z0-9])", "\x00", text)
    text = re.sub(r"\s+", "", text).replace("\x00", " ")
    return "".join(
        char
        for index, char in enumerate(text)
        if not unicodedata.category(char).startswith("P")
        or char in "-/%'"
        or (
            char in ".,"
            and index > 0
            and index + 1 < len(text)
            and text[index - 1].isdigit()
            and text[index + 1].isdigit()
        )
    ).strip()


def _is_governing_intro(line: str) -> bool:
    """Return True for colon-terminated lines introducing a condition or qualification."""
    stripped = line.strip()
    if not stripped or stripped[-1] not in ":：":
        return False
    return bool(
        _conditions(stripped)
        or _GOVERNING_INTRO_RE.search(stripped)
        or _SCOPE.search(stripped)
        or _negative(stripped) is not False
        or _OBLIGATION.search(stripped)
        or _RELATION.search(stripped)
    )


def _split_colon_condition(text: str) -> list[str]:
    """Split a colon-introduced governing condition from its consequent clause."""
    for match in _COLON_SPLIT_CANDIDATE.finditer(text):
        idx = match.start()
        if idx > 0 and idx + 1 < len(text):
            head = text[:idx].strip()
            tail = text[idx + 1 :].strip()
            if head and tail and _is_governing_intro(head + match.group()):
                return [head, tail]
    return [text]


def _contexts(text: str) -> list[str]:
    """Keep semicolon-related clauses and colon-introduced condition lists together."""
    contexts: list[str] = []
    pending_intro: str | None = None
    pending_used = False

    for raw_line in text.splitlines():
        if not raw_line.strip():
            if pending_intro is not None and not pending_used:
                contexts.append(pending_intro)
            pending_intro = None
            pending_used = False
            continue

        cleaned = _BULLET.sub("", raw_line).strip()
        if not cleaned:
            continue

        parts = [part.strip() for part in _SENTENCE_SPLIT.split(cleaned) if part.strip()]
        if not parts:
            continue

        if pending_intro is not None:
            sep = " " if pending_intro.endswith(":") else ""
            if not _is_governing_intro(parts[-1]):
                for part in parts:
                    contexts.append(f"{pending_intro}{sep}{part}")
                pending_used = True
                continue
            if len(parts) > 1:
                for part in parts[:-1]:
                    contexts.append(f"{pending_intro}{sep}{part}")
                pending_used = True
            elif not pending_used:
                contexts.append(pending_intro)
            pending_intro = parts[-1]
            pending_used = False
            continue

        if _is_governing_intro(parts[-1]):
            contexts.extend(parts[:-1])
            pending_intro = parts[-1]
            pending_used = False
        else:
            contexts.extend(parts)

    if pending_intro is not None and not pending_used:
        contexts.append(pending_intro)
    return contexts


def _clauses(text: str, evidence_ref: str = "") -> list[_Clause]:
    return [
        _Clause(_BULLET.sub("", part).strip(), context, evidence_ref)
        for context in _contexts(text)
        for group in re.split(r"[；;]", context)
        for segment in _split_colon_condition(group)
        for part in _CLAUSE_BREAK.split(segment)
        if _BULLET.sub("", part).strip()
    ]


def structurally_supported(sentence: str, chunks: list[Chunk]) -> bool:
    """Prove only complete source clauses, allowing punctuation and safe reordering.

    Critical-fact checks must run first: a copied consequent alone does not
    preserve a condition in its source sentence. Arbitrary substrings and lexical
    overlap are deliberately not proof of organized support.
    """
    whole = {normalized_clause(part) for chunk in chunks for part in _contexts(chunk.text)}
    if all(normalized_clause(part) in whole for part in _contexts(sentence)):
        return bool(_contexts(sentence))
    sources = [clause for chunk in chunks for clause in _clauses(chunk.text)]
    parts = _clauses(sentence)
    if not parts:
        return False
    for part in parts:
        matches = [
            source
            for source in sources
            if normalized_clause(source.text) == normalized_clause(part.text)
        ]
        if not matches:
            return False
        if not any(_complete_context_preserved(part, source) for source in matches):
            return False
    return True


def _complete_context_preserved(claim: _Clause, source: _Clause) -> bool:
    """A copied clause must retain any governing qualification or relationship."""
    source_context = normalized_clause(source.context)
    if normalized_clause(claim.context) == source_context:
        return True
    has_context_qualification = bool(
        _SCOPE.search(source.context)
        or _negative(source.context) is not False
        or _OBLIGATION.search(source.context)
    )
    if _RELATION.search(source.context):
        return False
    if not _conditions(source.context) and not (
        has_context_qualification and source_context != normalized_clause(source.text)
    ):
        return True
    if has_context_qualification:
        return False
    return sorted(normalized_clause(part.text) for part in _clauses(claim.context)) == sorted(
        normalized_clause(part.text) for part in _clauses(source.context)
    )


def _chinese_number(text: str) -> str:
    digits = dict(
        zip("零〇一二两三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9), strict=True)
    )
    units = {"十": 10, "百": 100, "千": 1000, "万": 10000}
    total = section = current = 0
    for char in text:
        if char in digits:
            current = digits[char]
        elif char == "万":
            total += (section + current) * units[char]
            section = current = 0
        else:
            section += (current or 1) * units[char]
            current = 0
    return str(total + section + current)


def _same_fact_slot(claim: str, source: str) -> bool:
    """Require a stable textual slot before naming a source value as required."""

    def skeleton(text: str) -> str:
        text = _DATE.sub("VALUE", text)
        text = _QUANTITY.sub("VALUE", text)
        text = re.sub(r"\bVALUE\b内|VALUE以内|VALUE之内", "VALUE", text)
        for _, pattern in _QUALIFIERS:
            prefix = pattern.removesuffix(r"\s*$")
            text = re.sub(prefix + r"\s*(?=VALUE)", "", text, flags=re.I)
        return _alignment_key(text)

    return skeleton(claim) == skeleton(source)


def _format_decimal(raw: str) -> str:
    dec = Decimal(raw.replace(",", ""))
    if dec == 0:
        return "0"
    text = format(dec, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _values(text: str) -> tuple[list[_Value], list[_Value]]:
    dates: list[_Value] = []
    for match in _DATE.finditer(text):
        value = "-".join(str(int(number)) for number in re.findall(r"\d+", match.group()))
        start, end = match.start(), match.end()
        qualification = ""
        before = text[max(0, start - 12) : start]
        bound = re.search(
            r"(?:截至|截止(?:到|于)?|不晚于|不早于|\bby\b|\bafter\b|\bbefore\b)\s*$", before, re.I
        )
        if bound is not None:
            start -= len(before) - bound.start()
            qualification = normalized_clause(bound.group())
        after = re.match(r"(?:之前|之后|以前|以后|起|前|后)", text[end:])
        if after is not None:
            qualification += normalized_clause(after.group())
            end += after.end()
        dates.append(_Value(value, "date", qualification, text[start:end], start, end))
    quantities: list[_Value] = []
    for match in _QUANTITY.finditer(text):
        if any(match.start() < date.end and match.end() > date.start for date in dates):
            continue
        raw_value = match.group("value").casefold()
        if raw_value in _ENGLISH_NUMBERS:
            value = _ENGLISH_NUMBERS[raw_value]
        elif re.fullmatch(_NUMBER, raw_value):
            value = _format_decimal(raw_value)
        else:
            value = _chinese_number(raw_value)
        unit = _UNITS.get((match.group("unit") or "").casefold(), "")
        start, end = match.start(), match.end()
        qualifier = ""
        before = text[max(0, start - 30) : start]
        for name, pattern in _QUALIFIERS:
            found = re.search(pattern, before, re.IGNORECASE)
            if found is not None:
                qualifier = name
                start -= len(before) - found.start()
                break
        after = re.match(r"(?:以内|之内|内)", text[end:])
        if after is not None:
            qualifier = "within"
            end += after.end()
        quantities.append(_Value(value, unit, qualifier, text[start:end].strip(), start, end))
    return dates, quantities


def _alignment_key(text: str) -> str:
    text = unicodedata.normalize("NFKC", _BULLET.sub("", text)).casefold()
    text = _DATE.sub(" VALUE ", text)
    text = _QUANTITY.sub(" VALUE ", text)
    text = _ALIGNMENT_NOISE.sub("", text)
    return normalized_clause(text)


def _tokens(text: str) -> set[str]:
    terms = set(re.findall(r"[a-z]+", text)) - {"value"}
    for run in re.findall(r"[㐀-鿿]+", text):
        terms.update(run[index : index + 2] for index in range(len(run) - 1))
    return terms


def _score(claim: str, source: str) -> float:
    left, right = _alignment_key(claim), _alignment_key(source)
    if not left or not right or not (_tokens(left) & _tokens(right)):
        return 0.0
    if left == right:
        return 1.0
    overlap = len(_tokens(left) & _tokens(right)) / min(len(_tokens(left)), len(_tokens(right)))
    return 0.65 * SequenceMatcher(None, left, right).ratio() + 0.35 * overlap


def _conditions(text: str) -> list[str]:
    return [match.group().strip() for match in _CONDITION.finditer(text)]


def _negative(text: str) -> bool | None:
    # Double negatives need semantics; do not diagnose their polarity by counting.
    if re.search(r"不得不|不能不|并非不|not\s+(?:un\w+|without)\b", text, re.IGNORECASE):
        return None
    # A numeric upper/lower bound is handled as qualification, not a negated verb.
    text = re.sub(
        r"不超过|不少于|不低于|不高于|不晚于|不早于|不多于|no (?:more|less) than",
        "",
        text,
        flags=re.I,
    )
    return bool(_NEGATIVE.search(text))


def critical_fact_issues(sentence: str, chunks: list[Chunk]) -> list[FactIssue]:
    """Return only locally observable differences in an aligned claim/source pair.

    Matching source clauses win over unrelated numbers elsewhere in the chunk.
    Ambiguous alternatives never produce a fabricated ``required`` fact. This
    bounded rule set is not a complete natural-language contradiction detector.
    """
    sources = [clause for chunk in chunks for clause in _clauses(chunk.text, chunk.chunk_id)]
    issues: list[FactIssue] = []
    for claim in _clauses(sentence):
        ranked = sorted(
            ((_score(claim.text, item.text), item) for item in sources),
            key=lambda row: row[0],
            reverse=True,
        )
        if not ranked or ranked[0][0] < 0.55:
            continue
        best_score = ranked[0][0]
        # A presentation-equivalent source is the least speculative alignment.
        exact = [
            item
            for _, item in ranked
            if normalized_clause(item.text) == normalized_clause(claim.text)
        ]
        aligned = exact or [item for score, item in ranked if score >= best_score - 0.04]
        outcomes = [_compare(claim, source) for source in aligned]
        if any(not outcome for outcome in outcomes):
            continue
        first = outcomes[0]
        signatures = {tuple((i.reason_code, i.required) for i in row) for row in outcomes}
        if len(signatures) != 1:
            source = aligned[0]
            issues.append(
                FactIssue(
                    "claim_not_supported",
                    "所引证据存在多种适用表述，无法确认该要点的关键事实。",
                    claim.text,
                    None,
                    source.evidence_ref,
                    source.context,
                )
            )
        else:
            issues.extend(first)
    # Multiple clauses can share the same governing condition. One diagnostic is enough.
    return list(dict.fromkeys(issues))


def _compare(claim: _Clause, source: _Clause) -> list[FactIssue]:
    result: list[FactIssue] = []

    def issue(code: str, message: str, actual: str | None, required: str | None) -> None:
        result.append(
            FactIssue(code, message, actual, required, source.evidence_ref, source.context)
        )

    draft_dates, draft_numbers = _values(claim.text)
    source_dates, source_numbers = _values(source.text)
    for draft, original, code in (
        (draft_dates, source_dates, "date_mismatch"),
        (draft_numbers, source_numbers, "numeric_mismatch"),
    ):
        if len(draft) == len(original) == 1:
            actual, required = draft[0], original[0]
            if normalized_clause(claim.text) == normalized_clause(source.text):
                continue
            if not _same_fact_slot(claim.text, source.text) or _negative(claim.text) != _negative(
                source.text
            ):
                issue(
                    "claim_not_supported",
                    "无法可靠确认要点数值与原文是否属于同一事实位置。",
                    actual.raw,
                    None,
                )
            elif actual.value != required.value:
                issue(
                    code,
                    f"要点写成“{actual.raw}”，所引原文为“{required.raw}”。",
                    actual.raw,
                    required.raw,
                )
            elif actual.unit != required.unit:
                issue(
                    "unit_mismatch",
                    f"要点的单位“{actual.raw}”与原文“{required.raw}”不一致。",
                    actual.raw,
                    required.raw,
                )
            elif actual.qualifier != required.qualifier:
                issue(
                    "condition_mismatch",
                    f"要点未保留原文“{required.raw}”的数量限定。",
                    actual.raw,
                    required.raw,
                )
        elif draft and {(v.value, v.unit, v.qualifier) for v in draft} != {
            (v.value, v.unit, v.qualifier) for v in original
        }:
            # Multiple values without a unique slot alignment are not enough to
            # assert which source value should replace a model value.
            issue(
                "claim_not_supported",
                "无法将要点的各个数值与所引原文中的对应事实可靠对齐。",
                claim.text,
                None,
            )

    claim_negative, source_negative = _negative(claim.text), _negative(source.text)
    if (
        claim_negative is not None
        and source_negative is not None
        and claim_negative != source_negative
    ):
        issue("negation_mismatch", "要点改变了所引原文的否定或禁止含义。", claim.text, source.text)
    elif (
        _OBLIGATION.search(source.text)
        and _PERMISSION.search(claim.text)
        and not _OBLIGATION.search(claim.text)
    ):
        issue(
            "condition_mismatch",
            "要点把原文中的必需条件改成了可选或许可。",
            claim.text,
            source.text,
        )

    source_condition_tokens = {_alignment_key(value) for value in _conditions(source.context)}
    for condition in _conditions(claim.context):
        if _alignment_key(condition) not in source_condition_tokens:
            issue(
                "claim_not_supported",
                "要点包含无法由所引原文确认的条件或适用范围。",
                condition,
                None,
            )
    draft_scope = {match.group().casefold() for match in _SCOPE.finditer(claim.text)}
    source_scope = {match.group().casefold() for match in _SCOPE.finditer(source.text)}
    if draft_scope != source_scope:
        issue("claim_not_supported", "要点的适用范围与所引原文无法可靠对齐。", claim.text, None)

    draft_conditions = normalized_clause(claim.context)
    for condition in _conditions(source.context):
        if normalized_clause(condition) not in draft_conditions:
            # Explicit identical condition text is a safe local check. A real
            # paraphrase of it needs semantics; avoid declaring a replacement
            # sentence, and report only the observed source qualification.
            issue(
                "condition_mismatch",
                f"要点未保留所引原文的条件“{condition}”。",
                claim.context,
                condition,
            )
    return result
