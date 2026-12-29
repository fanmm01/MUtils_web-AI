"""reStructuredText (.rst) help and documentation parser (standard library only)."""

from __future__ import annotations

import re
import unicodedata

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument
from docloc.parsers.base import FILE_TOO_LARGE_MESSAGE, ParseOptions, ParserCapability
from docloc.parsers.text import decode_text

_ADORNMENT_CHARS = frozenset("=-~^#*+_:`!")
_CODE_DIRECTIVE_RE = re.compile(
    r"^([ \t]*)\.\.[ \t]+(?:code-block|sourcecode|code|literal|parsed-literal)::(?:[ \t].*)?$",
    re.IGNORECASE,
)


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1 for ch in text)


def _is_adornment(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or line != line.lstrip():
        return None
    first = stripped[0]
    if first in _ADORNMENT_CHARS and all(ch == first for ch in stripped):
        return first
    return None


def _is_doctest_line(stripped: str) -> bool:
    return stripped in {">>>", "..."} or stripped.startswith((">>> ", "... "))


def _indent_of(line: str) -> int:
    expanded = line.expandtabs(8)
    return len(expanded) - len(expanded.lstrip(" "))


def _ends_with_unescaped_double_colon(stripped: str) -> bool:
    if not stripped.endswith("::"):
        return False
    pos = len(stripped) - 3
    backslashes = 0
    while pos >= 0 and stripped[pos] == "\\":
        backslashes += 1
        pos -= 1
    return (backslashes % 2) == 0


def _match_non_heading_fenced_span(lines: list[str], idx: int) -> int | None:
    """Return lines consumed for YAML frontmatter or single-column RST simple tables."""
    total = len(lines)
    stripped = lines[idx].strip()

    # YAML frontmatter at document start: --- ... --- (or ...)
    if idx == 0 and stripped == "---":
        limit = min(total, 200)
        for j in range(1, limit):
            cand = lines[j].strip()
            if cand in {"---", "..."} and j >= 2:
                return j + 1
        return None

    # Single-column RST simple table: border / header / border / row(s) / border
    over_char = _is_adornment(lines[idx])
    if (
        over_char is not None
        and idx + 4 < total
        and lines[idx + 1].strip() != ""
        and _is_adornment(lines[idx + 1]) is None
        and lines[idx + 2].strip() == stripped
        and lines[idx + 3].strip() != ""
    ):
        end_idx: int | None = None
        j = idx + 3
        limit = min(total, idx + 200)
        while j < limit and lines[j].strip() != "":
            if lines[j].strip() == stripped:
                end_idx = j
            j += 1
        if end_idx is not None:
            return end_idx - idx + 1

    return None


def _match_heading(lines: list[str], idx: int) -> tuple[str, int] | None:
    """Return ``(heading_text, lines_consumed)`` if ``lines[idx:]`` starts an RST heading."""
    total = len(lines)
    line = lines[idx]
    stripped = line.strip()

    over_char = _is_adornment(line)
    if (
        over_char is not None
        and idx + 2 < total
        and lines[idx + 1].strip() != ""
        and not _is_doctest_line(lines[idx + 1].strip())
        and _is_adornment(lines[idx + 1]) is None
        and _is_adornment(lines[idx + 2]) == over_char
        and len(lines[idx + 2].strip()) == len(stripped)
        and len(lines[idx + 2].strip()) >= _display_width(lines[idx + 1].strip())
    ):
        return lines[idx + 1].strip(), 3

    if (
        idx + 1 < total
        and _indent_of(line) == 0
        and stripped != ""
        and not _is_doctest_line(stripped)
        and over_char is None
        and _is_adornment(lines[idx + 1]) is not None
        and len(lines[idx + 1].strip()) >= _display_width(stripped)
    ):
        return stripped, 2

    return None


class RstParser:
    """Parse reStructuredText (.rst) documentation with heading & literal-block awareness."""

    extensions: tuple[str, ...] = ("rst",)

    def check_capability(self, kind: str) -> ParserCapability:
        return ParserCapability(kind=kind, available=True)

    def parse(
        self,
        data: bytes,
        options: ParseOptions,
        *,
        kind: str = "rst",
        source_name: str = "",
    ) -> ParsedDocument:
        if len(data) > options.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        text, encoding = decode_text(data, options)
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        blocks = self._rst_blocks(normalized)
        return ParsedDocument(
            blocks=blocks,
            source_name=source_name,
            format="rst",
            diagnostics=[f"decoded as {encoding}"],
            reading_text=normalized,
            reading_format="text",
        )

    @staticmethod
    def _rst_blocks(text: str) -> list[ParsedBlock]:
        if text == "":
            return []

        lines = text.split("\n")
        total = len(lines)
        blocks: list[ParsedBlock] = []
        buffer: list[str] = []
        start_line = 1
        last_line = 1
        heading: str | None = None
        literal_parent_indent: int | None = None
        pending_literal_indent: int | None = None

        def flush() -> None:
            nonlocal last_line
            while buffer and buffer[-1].strip() == "":
                buffer.pop()
                last_line -= 1
            if not buffer:
                return
            locator = Locator(
                kind=LocatorKind.TEXT_LINES,
                start_line=start_line,
                end_line=last_line,
                heading=heading,
            )
            blocks.append(
                ParsedBlock(
                    text="\n".join(buffer),
                    locator=locator,
                    heading=heading,
                )
            )
            buffer.clear()

        idx = 0
        while idx < total:
            number = idx + 1
            line = lines[idx]
            stripped = line.strip()

            if literal_parent_indent is not None:
                if stripped == "":
                    if buffer:
                        buffer.append(line)
                        last_line = number
                    idx += 1
                    continue
                if _indent_of(line) > literal_parent_indent:
                    if not buffer:
                        start_line = number
                    buffer.append(line)
                    last_line = number
                    idx += 1
                    continue
                flush()
                literal_parent_indent = None
                pending_literal_indent = None

            if pending_literal_indent is not None and stripped != "":
                if _indent_of(line) > pending_literal_indent:
                    literal_parent_indent = pending_literal_indent
                    pending_literal_indent = None
                    if not buffer:
                        start_line = number
                    buffer.append(line)
                    last_line = number
                    idx += 1
                    continue
                pending_literal_indent = None

            if stripped == "":
                flush()
                idx += 1
                continue

            directive_match = _CODE_DIRECTIVE_RE.match(line)
            if directive_match is not None:
                flush()
                start_line = number
                buffer.append(line)
                last_line = number
                literal_parent_indent = _indent_of(directive_match.group(1))
                idx += 1
                continue

            non_heading_span = _match_non_heading_fenced_span(lines, idx)
            if non_heading_span is not None:
                flush()
                start_line = number
                buffer.extend(lines[idx : idx + non_heading_span])
                last_line = number + non_heading_span - 1
                flush()
                idx += non_heading_span
                continue

            matched_heading = _match_heading(lines, idx)
            if matched_heading is not None:
                heading_text, span = matched_heading
                flush()
                heading = heading_text
                start_line = number
                buffer.extend(lines[idx : idx + span])
                last_line = number + span - 1
                flush()
                idx += span
                continue

            if not buffer:
                start_line = number
            buffer.append(line)
            last_line = number
            if _ends_with_unescaped_double_colon(stripped):
                pending_literal_indent = _indent_of(line)
            idx += 1

        flush()
        return blocks


__all__ = ["RstParser"]
