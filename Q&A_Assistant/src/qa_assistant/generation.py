from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass

from qa_contracts.answers import (
    DraftFragment,
    DraftSentence,
    GenerationRequest,
    ValidationIssue,
)
from qa_contracts.errors import EvidenceInsufficient
from qa_contracts.models import RoleBinding


def _split_complete_objects(text: str) -> tuple[list[str], str] | None:
    """Split concatenated JSON objects into complete texts plus the tail.

    ``None`` means no complete object is available yet, so the buffer keeps
    waiting instead of emitting a fragment before its closing brace arrives.
    """
    decoder = json.JSONDecoder()
    objects: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        while index < length and text[index].isspace():
            index += 1
        if index >= length:
            break
        try:
            _value, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            if not objects:
                return None
            return objects, text[index:]
        objects.append(text[index:end])
        index = end
    if not objects:
        return None
    return objects, ""


class GroundedGenerator:
    def __init__(self, *, generator: object) -> None:
        self._generator = generator

    async def generate(
        self, request: GenerationRequest, binding: RoleBinding
    ) -> AsyncIterator[DraftSentence]:
        if not isinstance(request, GenerationRequest) or binding.role.value != "generator":
            raise ValueError("generation requires a pinned request and generator role binding")
        buffer = SentenceBuffer()
        async for fragment in self._generator.stream(request, binding):
            for sentence in buffer.feed(fragment):
                yield sentence
        for sentence in buffer.finish():
            yield sentence


class GeneratorFormatInvalid(EvidenceInsufficient):
    """A refused model output, carrying a content-free structural description.

    A grounded model copies corpus text verbatim, so the raw output must not be
    logged by default: the diagnostic log would become a corpus copy. The
    structure (length, JSON-ness, key names, fence/prose framing) is enough to
    identify the practical failure modes, and the raw excerpt stays available on
    the exception for an operator who explicitly enables excerpt logging.
    """

    #: Hard cap on the retained excerpt; enough to show JSON shape and key names.
    MAX_EXCERPT = 600

    def __init__(self, reason: str, excerpt: str) -> None:
        super().__init__(reason)
        self.excerpt = _excerpt(excerpt)
        self.shape = describe_output(excerpt)


def _excerpt(text: str) -> str:
    """One-line, control-free, bounded view of the offending model output."""
    collapsed = " ".join(str(text).split())
    if len(collapsed) > GeneratorFormatInvalid.MAX_EXCERPT:
        collapsed = collapsed[: GeneratorFormatInvalid.MAX_EXCERPT] + "…"
    return collapsed


def describe_output(raw: str) -> str:
    """Return a content-free description of a rejected model output.

    Deliberately reports only structural facts: length, whether it parses as
    JSON, the key set, fence/prose framing. Those are exactly the failure modes
    seen in practice (``citation`` vs ``citation_ids``, markdown fences, prose
    around the object) and none of them require logging the model's sentences.
    """
    collapsed = " ".join(str(raw).split())
    fenced = collapsed.startswith("```")
    candidate = collapsed
    if fenced:
        # Strip the fence so the *key names* remain diagnosable; the body itself
        # is still never logged.
        body = collapsed[3:]
        if body.lower().startswith("json"):
            body = body[4:]
        candidate = body.rsplit("```", 1)[0].strip()
    keys: list[str] = []
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError:
        kind = "not_json"
    else:
        if isinstance(value, dict):
            keys = sorted(str(key) for key in value)
            kind = "object"
        elif isinstance(value, list):
            kind = "list"
        else:
            kind = type(value).__name__
    has_prose = bool(collapsed) and not collapsed.startswith(("{", "```"))
    return f"len={len(collapsed)} kind={kind} keys={keys} fenced={fenced} prose={has_prose}"


class SentenceBuffer:
    """Decode complete JSONL sentences without inventing citation identities."""

    def __init__(self) -> None:
        self._pending = ""
        self._counter = 0

    def feed(self, fragment: DraftFragment) -> list[DraftSentence]:
        if not isinstance(fragment, DraftFragment):
            raise TypeError("sentence buffering accepts DraftFragment values only")
        self._pending += fragment.text
        sentences: list[DraftSentence] = []
        # Models do not reliably put one object per line: qwen3 also emits two
        # complete objects on one line. Emit every *complete* object and keep
        # the trailing partial text so a valid answer is not failed by framing.
        while True:
            split = _split_complete_objects(self._pending)
            if split is None:
                break
            objects, remainder = split
            self._pending = remainder
            sentences.extend(self._decode(text) for text in objects)
            if not remainder.strip():
                break
        return sentences

    def finish(self) -> list[DraftSentence]:
        pending = self._pending.strip()
        self._pending = ""
        if not pending:
            return []
        split = _split_complete_objects(pending)
        if split is not None and not split[1].strip():
            return [self._decode(text) for text in split[0]]
        return [self._decode(pending)]

    def _decode(self, line: str) -> DraftSentence:
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise GeneratorFormatInvalid("generator_format_invalid", line) from exc
        if not isinstance(value, dict) or set(value) != {"text", "citation_ids"}:
            # A model that renames or adds keys (qwen3 sometimes emits
            # ``citation``) is not trusted to have cited real evidence; refuse
            # with a category instead of guessing or failing silently.
            raise GeneratorFormatInvalid("generator_format_invalid", line)
        if not isinstance(value["text"], str) or not value["text"].strip():
            raise GeneratorFormatInvalid("generator_format_invalid", line)
        citation_ids = value["citation_ids"]
        if (
            not isinstance(citation_ids, list)
            or not citation_ids
            or any(not isinstance(item, str) or not item for item in citation_ids)
            or len(citation_ids) != len(set(citation_ids))
        ):
            raise GeneratorFormatInvalid("generator_format_invalid", line)
        self._counter += 1
        return DraftSentence(
            sentence_id=f"draft-{self._counter}", text=value["text"], citation_ids=citation_ids
        )


class ParseIssue(ValidationIssue):
    """A bounded output diagnostic; never an answer fragment."""


def _unfence(raw: str) -> str:
    value = raw.strip()
    if value.startswith("```"):
        first_line, separator, body = value.partition("\n")
        if separator and first_line.strip().casefold() in {"```", "```json"}:
            value = body.strip()
            if value.endswith("```"):
                value = value[:-3].rstrip()
    return value


@dataclass(frozen=True)
class SelectedQuote:
    ref: int
    target: str
    quote: str


def parse_selection(
    raw: str, allowed: set[int],
) -> tuple[list[int], list[SelectedQuote], list[ValidationIssue]]:
    """Accept an unambiguous selection only; [] is a successful decision."""
    try:
        value = json.loads(_unfence(raw))
    except json.JSONDecodeError:
        value = None
    selected = value.get("selected") if isinstance(value, dict) else value
    if (
        not isinstance(selected, list)
        or (isinstance(value, dict) and set(value) - {"selected", "evidence"})
        or any(type(ref) is not int or ref not in allowed for ref in selected)
    ):
        return [], [], [
            ValidationIssue(
                reason_code="selector_format_invalid",
                field_path="selected",
                message="selected必须是允许编号组成的整数数组；可以为空数组。",
                actual=raw[:600],
                required=json.dumps(sorted(allowed)),
                offending_text=raw[:600],
            )
        ]
    rows = value.get("evidence", []) if isinstance(value, dict) else []
    if not isinstance(rows, list) or len(rows) > 12 or any(
        not isinstance(row, dict)
        or set(row) != {"ref", "target", "quote"}
        or type(row["ref"]) is not int or row["ref"] not in selected
        or not isinstance(row["target"], str) or not 1 <= len(row["target"].strip()) <= 120
        or not isinstance(row["quote"], str) or not 1 <= len(row["quote"].strip()) <= 300
        for row in rows
    ):
        return [], [], [ValidationIssue(
            reason_code="selector_evidence_invalid", field_path="evidence",
            message="证据必须包含已选编号、问题原词和候选中的原文片段。",
        )]
    return list(dict.fromkeys(selected)), [SelectedQuote(**row) for row in rows], []


def _parse_point_item(
    value: object, *, position: int, repair: bool
) -> DraftSentence | ParseIssue:
    point_id = str(value.get("point_id", "")) if isinstance(value, dict) else ""
    if isinstance(value, ParseIssue):
        return value
    error = ""
    field = "output"
    if not isinstance(value, dict):
        error = "每个要点必须是包含text和citation_ids的JSON对象。"
    else:
        item = dict(value)
        if "citation" in item and "citation_ids" not in item:
            item["citation_ids"] = item.pop("citation")
        if isinstance(item.get("citation_ids"), str):
            item["citation_ids"] = [item["citation_ids"]]
        refs = item.get("citation_ids")
        if set(item) - {"text", "citation_ids", "point_id"}:
            error = "要点包含未知字段，只允许text、citation_ids及修正时的point_id。"
        elif not isinstance(item.get("text"), str) or not item["text"].strip():
            field, error = "text", "text必须是非空字符串。"
        elif (
            not isinstance(refs, list)
            or not refs
            or any(not isinstance(ref, str) or not ref for ref in refs)
        ):
            field, error = "citation_ids", "citation_ids必须是非空的引用编号字符串数组。"
        elif repair and not point_id:
            field, error = "point_id", "修正要点必须指明服务端分配的point_id。"
        else:
            return DraftSentence(
                sentence_id=point_id if repair else f"point-{position}",
                text=item["text"].strip(),
                citation_ids=list(dict.fromkeys(refs)),
            )
    return ParseIssue(
        point_id=point_id,
        reason_code="generator_format_invalid",
        field_path=field,
        message=error,
        offending_text=json.dumps(value, ensure_ascii=False)[:600],
    )


def _parse_points_detailed(
    raw: str, *, repair: bool = False, max_points: int = 32
) -> tuple[list[DraftSentence | ParseIssue], list[ParseIssue], list[str]]:
    text = _unfence(raw)
    values: list[object] = []
    item_rows: list[DraftSentence | ParseIssue] = []
    envelope_issues: list[ParseIssue] = []
    abandoned: list[str] = []
    decoder = json.JSONDecoder()
    offset = 0
    while offset < len(text):
        while offset < len(text) and text[offset].isspace():
            offset += 1
        if offset == len(text):
            break
        try:
            value, end = decoder.raw_decode(text, offset)
        except json.JSONDecodeError:
            envelope_issues.append(
                ParseIssue(
                    reason_code="generator_format_invalid",
                    field_path="output",
                    message="JSON边界损坏或输出不完整；请按给定schema重新返回这一目标。",
                    offending_text=text[offset : offset + 600],
                )
            )
            break
        offset = end
        if isinstance(value, dict) and ("repairs" if repair else "points") in value:
            key = "repairs" if repair else "points"
            rows = value.get(key)
            permitted = {key, "abandoned"} if repair else {key}
            if isinstance(rows, list) and set(value) <= permitted:
                values.extend(rows)
                dropped = value.get("abandoned", [])
                if (
                    repair
                    and isinstance(dropped, list)
                    and all(isinstance(item, str) for item in dropped)
                ):
                    abandoned.extend(dropped)
                elif repair:
                    envelope_issues.append(
                        ParseIssue(
                            reason_code="generator_format_invalid",
                            field_path="abandoned",
                            message="abandoned必须是服务端目标ID的字符串数组。",
                        )
                    )
            else:
                envelope_issues.append(
                    ParseIssue(
                        point_id=str(value.get("point_id", "")),
                        reason_code="generator_format_invalid",
                        field_path="output",
                        message="要点包含未知字段，只允许text、citation_ids及修正时的point_id。",
                        offending_text=json.dumps(value, ensure_ascii=False)[:600],
                    )
                )
        elif isinstance(value, list):
            values.extend(value)
        else:
            values.append(value)
    for position, value in enumerate(values[:max_points], start=1):
        item_rows.append(_parse_point_item(value, position=position, repair=repair))
    if len(values) > max_points:
        item_rows.append(
            ParseIssue(
                reason_code="point_limit_exceeded",
                field_path="points",
                message=f"要点超过本轮上限{max_points}，超出部分未采用。",
            )
        )
    if not values and not abandoned and not envelope_issues and text not in {"[]", '{"points":[]}'}:
        # Empty output differs from a model explicitly declining to assert facts.
        if not text:
            envelope_issues.append(
                ParseIssue(
                    reason_code="generator_format_invalid",
                    field_path="output",
                    message="模型输出为空；请返回符合schema的要点或显式空数组。",
                )
            )
    return item_rows, envelope_issues, abandoned


def parse_points(
    raw: str, *, repair: bool = False, max_points: int = 32
) -> tuple[list[DraftSentence | ParseIssue], list[str]]:
    """Parse bounded points without losing valid siblings or guessing broken JSON.

    Structured envelopes/arrays are preferred. Complete concatenated JSON objects
    remain readable. A damaged JSON boundary stops the tail, but field errors in
    one complete object do not discard its valid siblings.
    """
    item_rows, envelope_issues, abandoned = _parse_points_detailed(
        raw, repair=repair, max_points=max_points
    )
    return [*item_rows, *envelope_issues], abandoned


class PointStreamBuffer:
    """Emit complete top-level point objects from a streamed JSON envelope.

    The root stays buffered until its shape is unambiguous. Complete point
    objects can be verified before the envelope closes. Invalid JSON boundaries
    stop parsing; previously returned objects remain usable.
    """

    def __init__(self, *, repair: bool = False, max_points: int = 32) -> None:
        self.repair = repair
        self.max_points = max_points
        self._raw = ""
        self._cursor = 0
        self._started = False
        self._finished_points = False
        self._stopped = False
        self._count = 0

    def feed(self, fragment: DraftFragment) -> list[DraftSentence | ParseIssue]:
        self._raw += fragment.text
        if self._stopped or self._finished_points:
            return []
        if not self._started:
            key = "repairs" if self.repair else "points"
            root = re.match(
                rf'\s*(?:```(?:(?i:json))?\s+)?(?:\{{\s*"{key}"\s*:\s*)?\[', self._raw
            )
            if root is None:
                # Bare objects/JSONL are decoded at finish; waiting also handles
                # a field name split across fragments without guessing a root.
                return []
            self._cursor = root.end()
            self._started = True
        output: list[DraftSentence | ParseIssue] = []
        decoder = json.JSONDecoder()
        while self._cursor < len(self._raw):
            while self._cursor < len(self._raw) and self._raw[self._cursor].isspace():
                self._cursor += 1
            if self._cursor >= len(self._raw):
                break
            char = self._raw[self._cursor]
            if char == ",":
                self._cursor += 1
                continue
            if char == "]":
                self._finished_points = True
                break
            try:
                value, end = decoder.raw_decode(self._raw, self._cursor)
            except json.JSONDecodeError:
                break
            self._cursor = end
            self._count += 1
            if self._count > self.max_points:
                self._stopped = True
                output.append(
                    ParseIssue(
                        reason_code="point_limit_exceeded",
                        field_path="points",
                        message="整理要点超过本轮上限，超出部分未采用。",
                    )
                )
                break
            output.append(
                _parse_point_item(value, position=self._count, repair=self.repair)
            )
        return output

    def finish(self) -> tuple[list[DraftSentence | ParseIssue], list[str]]:
        if not self._started:
            return parse_points(self._raw, repair=self.repair, max_points=self.max_points)
        if not self._stopped and not self._finished_points:
            return [
                ParseIssue(
                    reason_code="generator_format_invalid",
                    field_path="output",
                    message="JSON边界损坏或输出不完整，保留此前完整要点，请修正剩余目标。",
                    offending_text=self._raw[self._cursor : self._cursor + 600],
                )
            ], []
        # Parse the entire envelope strictly to detect a broken tail, unknown
        # root fields, or invalid abandoned list; do not send point rows twice.
        _item_rows, envelope_issues, abandoned = _parse_points_detailed(
            self._raw, repair=self.repair, max_points=self.max_points
        )
        propagated = [
            row for row in envelope_issues if row.field_path in {"output", "abandoned"}
        ]
        return propagated, abandoned
