"""Plain-text and Markdown parser implementation."""

from __future__ import annotations

import re
from codecs import BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF32_BE, BOM_UTF32_LE

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument
from docloc.parsers.base import FILE_TOO_LARGE_MESSAGE, ParseOptions, ParserCapability

_FENCE_OPEN_RE = re.compile(r"^ {0,3}(?:(`{3,})([^`]*)|(~{3,})(.*))$")
_ATX_LINE_RE = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_MAX_C0_CONTROL_RATIO = 0.05
_ALLOWED_C0_CHARS = frozenset("\t\n\r\f")

_BOM_ENCODINGS: tuple[tuple[bytes, str], ...] = (
    (BOM_UTF32_LE, "utf-32"),
    (BOM_UTF32_BE, "utf-32"),
    (BOM_UTF16_LE, "utf-16"),
    (BOM_UTF16_BE, "utf-16"),
)


def _reject_binary_text(text: str) -> None:
    if "\x00" in text:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "file appears to contain binary content")
    if not text:
        return
    bad_c0 = sum(1 for ch in text if ord(ch) < 0x20 and ch not in _ALLOWED_C0_CHARS)
    if bad_c0 and (bad_c0 / len(text)) > _MAX_C0_CONTROL_RATIO:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "file appears to contain binary content")


def decode_text(data: bytes, options: ParseOptions) -> tuple[str, str]:
    """Decode raw bytes honoring BOM markers and configured fallback encodings."""
    for bom, encoding in _BOM_ENCODINGS:
        if data.startswith(bom):
            try:
                text = data.decode(encoding)
            except UnicodeError as exc:
                raise ParseError(
                    ErrorCode.UNSUPPORTED_ENCODING,
                    "text encoding could not be detected",
                ) from exc
            _reject_binary_text(text)
            return text, encoding

    for encoding in options.encoding_fallbacks:
        try:
            text = data.decode(encoding)
        except (LookupError, TypeError, UnicodeError):
            continue
        _reject_binary_text(text)
        return text, encoding

    raise ParseError(
        ErrorCode.UNSUPPORTED_ENCODING,
        "text encoding could not be detected",
    )


def parse_line_blocks(text: str, *, is_markdown: bool) -> list[ParsedBlock]:
    """Split normalized text or Markdown into line-located blocks with fence protection."""
    if text == "":
        return []

    blocks: list[ParsedBlock] = []
    buffer: list[str] = []
    start_line = 1
    last_line = 1
    heading: str | None = None
    fence_char: str | None = None
    fence_len = 0
    fence_close_re: re.Pattern[str] | None = None

    def flush() -> None:
        if not buffer:
            return

        locator_kind = LocatorKind.MARKDOWN_LINES if is_markdown else LocatorKind.TEXT_LINES
        locator = Locator(
            kind=locator_kind,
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

    for number, line in enumerate(text.split("\n"), start=1):
        if is_markdown and fence_char is not None:
            if not buffer:
                start_line = number
            buffer.append(line)
            last_line = number

            if fence_close_re is not None and fence_close_re.match(line):
                fence_char = None
                fence_len = 0
                fence_close_re = None
            continue

        if is_markdown:
            fence_match = _FENCE_OPEN_RE.match(line)
            if fence_match is not None:
                if not buffer:
                    start_line = number
                buffer.append(line)
                last_line = number

                marker = fence_match.group(1) or fence_match.group(3)
                fence_char = marker[0]
                fence_len = len(marker)
                fence_close_re = re.compile(
                    rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$"
                )
                continue

        stripped = line.strip()
        if stripped == "":
            flush()
            continue

        if is_markdown:
            heading_match = _ATX_LINE_RE.match(line)
            if heading_match is not None:
                flush()
                heading = heading_match.group(1).strip()
                buffer.append(line)
                start_line = number
                last_line = number
                continue

        if not buffer:
            start_line = number
        buffer.append(line)
        last_line = number

    flush()
    return blocks


class TextParser:
    """Parse plain-text and Markdown documents into line-located blocks."""

    extensions: tuple[str, ...] = ("md", "markdown", "txt")

    def check_capability(self, kind: str) -> ParserCapability:
        return ParserCapability(kind=kind, available=True)

    def parse(
        self,
        data: bytes,
        options: ParseOptions,
        *,
        kind: str,
        source_name: str = "",
    ) -> ParsedDocument:
        if len(data) > options.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        text, encoding = decode_text(data, options)
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        normalized_kind = kind.lower().lstrip(".")
        is_markdown = normalized_kind in {"md", "markdown"}
        blocks = parse_line_blocks(normalized, is_markdown=is_markdown)

        return ParsedDocument(
            blocks=blocks,
            source_name=source_name,
            format="md" if is_markdown else "txt",
            diagnostics=[f"decoded as {encoding}"],
            reading_text=normalized,
            reading_format="markdown" if is_markdown else "text",
        )

    _line_blocks = staticmethod(parse_line_blocks)


__all__ = ["TextParser", "decode_text", "parse_line_blocks"]
