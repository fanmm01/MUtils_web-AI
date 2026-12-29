"""HTML/HTM document parsing via BeautifulSoup (stdlib html.parser backend)."""

from __future__ import annotations

import codecs
import importlib.util
import re
import warnings
from typing import Any

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument, TableRow
from docloc.parsers.base import (
    FILE_TOO_LARGE_MESSAGE,
    ParseOptions,
    ParserCapability,
    is_safe_web_encoding,
    missing_dependency_hint,
)
from docloc.parsers.text import _reject_binary_text, decode_text

_INSTALL_HINT = missing_dependency_hint("beautifulsoup4")
_XHTML_NS = "http://www.w3.org/1999/xhtml"
_IGNORED_HTML_BYTES_RE = re.compile(
    rb"<!--(?:.*?-->|.*)|<(script|style)\b[^>]*>.*?(?:</\1\s*>|$)",
    re.IGNORECASE | re.DOTALL,
)
_CP1252_SMART_PUNCT = frozenset({0x85, 0x91, 0x92, 0x93, 0x94, 0x96, 0x97})
_META_CHARSET_RE = re.compile(
    rb"<meta\b[^>]*?(?:[\s;'\"]charset)\s*=\s*['\"]?\s*([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_XML_ENCODING_RE = re.compile(
    rb"<\?xml[^>]+encoding\s*=\s*['\"]([A-Za-z0-9._-]+)['\"]",
    re.IGNORECASE,
)
_WIDE_BOM_ENCODINGS: tuple[tuple[bytes, str], ...] = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)
_MAX_CELL_SPAN = 64
_MAX_TABLE_COLS = 256
_MAX_TABLE_CELLS = 10_000
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_BLOCK_TAGS = frozenset(
    {
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "p",
        "div",
        "section",
        "article",
        "main",
        "aside",
        "header",
        "footer",
        "nav",
        "ul",
        "ol",
        "li",
        "dl",
        "dt",
        "dd",
        "table",
        "blockquote",
        "pre",
        "figure",
        "figcaption",
        "details",
        "summary",
        "address",
        "form",
        "fieldset",
        "center",
        "hr",
    }
)
_BREAK_TAGS = _BLOCK_TAGS | frozenset(
    {
        "br",
        "hr",
        "tr",
        "td",
        "th",
        "caption",
        "thead",
        "tbody",
        "tfoot",
        "textarea",
        "iframe",
    }
)
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
_META_TAGS = frozenset({"title", "meta", "link", "base"})
_TABLE_STRUCTURE_TAGS = frozenset({"td", "th", "tr", "thead", "tbody", "tfoot", "caption"})
_SECTION_TAGS = frozenset({"thead", "tbody", "tfoot"})


def _canonical_encoding_name(name: str) -> str | None:
    try:
        return codecs.lookup(name).name.lower()
    except LookupError:
        return None


def _looks_like_cp1252_smart_punct(raw: bytes) -> bool:
    """Return True when non-ASCII bytes are isolated CP1252 punctuation without CJK context."""
    n = len(raw)
    has_smart_punct = False
    i = 0
    while i < n:
        b0 = raw[i]
        if b0 < 0x80:
            i += 1
            continue
        if i + 1 < n:
            b1 = raw[i + 1]
            if 0x81 <= b0 <= 0xFE and 0xA1 <= b1 <= 0xFE:
                return False
        if b0 in _CP1252_SMART_PUNCT:
            prev_ascii = i == 0 or raw[i - 1] < 0x80
            next_ascii = i + 1 >= n or raw[i + 1] < 0x80
            if prev_ascii or next_ascii:
                has_smart_punct = True
        i += 1
    return has_smart_punct


def decode_html(data: bytes, options: ParseOptions) -> tuple[str, str]:
    """Decode HTML/XHTML bytes honoring BOM, <meta charset>, <?xml encoding?>, and fallbacks."""
    for bom, encoding in _WIDE_BOM_ENCODINGS:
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

    if data.startswith(codecs.BOM_UTF8):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            pass
        else:
            _reject_binary_text(text)
            return text, "utf-8-sig"

    sample = data[:4096]
    sample = _IGNORED_HTML_BYTES_RE.sub(b" ", sample)
    for pattern in (_META_CHARSET_RE, _XML_ENCODING_RE):
        match = pattern.search(sample)
        if match is None:
            continue
        declared = match.group(1).decode("ascii", errors="ignore").strip()
        if not declared or not is_safe_web_encoding(declared):
            continue
        canonical = _canonical_encoding_name(declared)
        if canonical is None:
            continue
        if canonical.startswith(("utf-16", "utf-32")):
            continue
        try:
            text = data.decode(declared)
        except (LookupError, UnicodeError):
            pass
        else:
            _reject_binary_text(text)
            return text, declared

    try:
        text, enc = decode_text(data, options)
    except ParseError as exc:
        if exc.code == ErrorCode.UNSUPPORTED_ENCODING:
            try:
                text = data.decode("cp1252")
            except UnicodeError:
                pass
            else:
                _reject_binary_text(text)
                return text, "cp1252"
        raise
    if (
        enc.lower() in ("gb18030", "gbk", "gb2312")
        and any(e.strip().lower() in ("utf-8", "utf-8-sig") for e in options.encoding_fallbacks)
        and _looks_like_cp1252_smart_punct(data)
    ):
        try:
            cp1252_text = data.decode("cp1252")
        except UnicodeError:
            pass
        else:
            _reject_binary_text(cp1252_text)
            return cp1252_text, "cp1252"
    return text, enc


def _collapse_ws(text: str) -> str:
    return " ".join(text.split())


def _collect_xhtml_prefixes(soup: Any, tag_type: type[Any]) -> frozenset[str]:
    prefixes: set[str] = set()
    stack: list[Any] = [soup]
    while stack:
        node = stack.pop()
        if isinstance(node, tag_type):
            for attr_name, attr_val in node.attrs.items():
                if not isinstance(attr_name, str):
                    continue
                lower_attr = attr_name.lower()
                if lower_attr.startswith("xmlns:"):
                    val = attr_val if isinstance(attr_val, str) else ""
                    if val.strip() == _XHTML_NS:
                        prefix = lower_attr.split(":", 1)[1].strip()
                        if prefix:
                            prefixes.add(prefix)
            stack.extend(node.children)
        elif hasattr(node, "children"):
            stack.extend(node.children)
    return frozenset(prefixes)


def _local_name(tag_name: str | None, xhtml_prefixes: frozenset[str]) -> str:
    lower = (tag_name or "").lower()
    if xhtml_prefixes and ":" in lower:
        prefix, local = lower.split(":", 1)
        if prefix in xhtml_prefixes:
            return local
    return lower


def _parse_span_attr(cell: Any, attr: str) -> int:
    raw = cell.get(attr)
    if raw is None:
        return 1
    text = str(raw).strip()
    if not text:
        return 1
    digits = []
    for ch in text:
        if ch.isdigit():
            digits.append(ch)
        else:
            break
    if not digits:
        return 1
    value = int("".join(digits))
    if value <= 0:
        return 1
    return min(value, _MAX_CELL_SPAN)


def _extract_pre_text(
    el: Any,
    comment_types: tuple[type[Any], ...],
    nav_type: type[Any],
    tag_type: type[Any],
    xhtml_prefixes: frozenset[str],
) -> str:
    """Iteratively extract <pre> text turning <br> elements into newlines."""
    parts: list[str] = []
    stack: list[Any] = list(reversed(list(el.children)))
    while stack:
        item = stack.pop()
        if isinstance(item, comment_types):
            continue
        if isinstance(item, nav_type):
            parts.append(str(item))
            continue
        if not isinstance(item, tag_type):
            continue
        tname = _local_name(item.name, xhtml_prefixes)
        if tname in _SKIP_TAGS:
            continue
        if tname == "br":
            parts.append("\n")
            continue
        stack.extend(reversed(list(item.children)))
    return "".join(parts).replace("\r\n", "\n").replace("\r", "\n").strip("\n")


def _extract_inline_text(
    el: Any,
    comment_types: tuple[type[Any], ...],
    nav_type: type[Any],
    tag_type: type[Any],
    xhtml_prefixes: frozenset[str] = frozenset(),
    *,
    stop_at_table_tags: bool = False,
) -> str:
    """Iteratively extract inline text without phantom spaces or recursion overflow."""
    parts: list[str] = []
    # Explicit stack entries: ("node", item, stop_flag) or ("space", None, False)
    stack: list[tuple[str, Any, bool]] = [
        ("node", child, stop_at_table_tags) for child in reversed(list(el.children))
    ]
    while stack:
        kind, item, stop_here = stack.pop()
        if kind == "space":
            parts.append(" ")
            continue
        if isinstance(item, comment_types):
            continue
        if isinstance(item, nav_type):
            parts.append(str(item))
            continue
        if not isinstance(item, tag_type):
            continue
        tname = _local_name(item.name, xhtml_prefixes)
        if tname in _SKIP_TAGS:
            continue
        if stop_here and tname in _TABLE_STRUCTURE_TAGS:
            continue
        child_stop = False if tname == "table" else stop_here
        if tname in ("br", "hr"):
            parts.append(" ")
            continue
        if tname in _BREAK_TAGS:
            parts.append(" ")
            stack.append(("space", None, False))
        for child in reversed(list(item.children)):
            stack.append(("node", child, child_stop))
    return "".join(parts)


def _collect_block_ancestors(
    root: Any,
    tag_type: type[Any],
    xhtml_prefixes: frozenset[str] = frozenset(),
) -> set[int]:
    """Return object IDs of all ancestors of block-level tags in a single O(N) pass."""
    ancestors: set[int] = set()
    for node in root.descendants:
        if not isinstance(node, tag_type):
            continue
        name = _local_name(node.name, xhtml_prefixes)
        if name in _BLOCK_TAGS:
            parent = node.parent
            while parent is not None:
                pid = id(parent)
                if pid in ancestors:
                    break
                ancestors.add(pid)
                parent = parent.parent
    return ancestors


def _extract_table_content(
    table_tag: Any,
    comment_types: tuple[type[Any], ...],
    nav_type: type[Any],
    tag_type: type[Any],
    xhtml_prefixes: frozenset[str],
) -> tuple[str | None, list[TableRow]]:
    """Extract caption and rows in thead -> tbody -> tfoot order with bounded span expansion."""
    caption_text: str | None = None
    section_groups: dict[str, list[list[list[Any]]]] = {
        "thead": [],
        "tbody": [],
        "tfoot": [],
    }

    # Walk the table without descending into nested <table> elements.
    # Handles malformed unclosed <td>/<th>/<tr> trees created by html.parser.
    stack: list[tuple[str, Any]] = [
        ("node", child) for child in reversed(list(table_tag.children))
    ]
    current_group: list[list[Any]] | None = None
    current_row: list[Any] | None = None

    while stack:
        action, item = stack.pop()
        if action == "pop_group":
            current_group = item
            current_row = None
            continue
        if not isinstance(item, tag_type):
            continue
        tname = _local_name(item.name, xhtml_prefixes)
        if tname in _SKIP_TAGS or tname == "table":
            continue
        if tname == "caption":
            if caption_text is None:
                cap = _collapse_ws(
                    _extract_inline_text(item, comment_types, nav_type, tag_type, xhtml_prefixes)
                )
                if cap:
                    caption_text = cap
            continue
        if tname in _SECTION_TAGS:
            new_group: list[list[Any]] = []
            section_groups[tname].append(new_group)
            stack.append(("pop_group", current_group))
            current_group = new_group
            current_row = None
            for child in reversed(list(item.children)):
                stack.append(("node", child))
            continue
        if tname == "tr":
            if current_group is None:
                current_group = []
                section_groups["tbody"].append(current_group)
            current_row = []
            current_group.append(current_row)
            for child in reversed(list(item.children)):
                stack.append(("node", child))
            continue
        if tname in ("td", "th"):
            if current_group is None:
                current_group = []
                section_groups["tbody"].append(current_group)
            if current_row is None:
                current_row = []
                current_group.append(current_row)
            current_row.append(item)
            # Continue descending to find unclosed sibling <td>/<th>/<tr> nested inside this cell.
            for child in reversed(list(item.children)):
                stack.append(("node", child))
            continue
        for child in reversed(list(item.children)):
            stack.append(("node", child))

    rows: list[TableRow] = []
    row_number = 0
    total_cells = 0

    for sec_name in ("thead", "tbody", "tfoot"):
        for group_rows in section_groups[sec_name]:
            pending_spans: dict[int, tuple[int, str]] = {}
            for raw_cells in group_rows:
                row_number += 1
                expanded: list[str] = []
                col_idx = 0

                for cell in raw_cells:
                    while col_idx in pending_spans and col_idx < _MAX_TABLE_COLS:
                        rem, val = pending_spans[col_idx]
                        expanded.append(val)
                        if rem <= 1:
                            del pending_spans[col_idx]
                        else:
                            pending_spans[col_idx] = (rem - 1, val)
                        col_idx += 1
                    cell_text = _collapse_ws(
                        _extract_inline_text(
                            cell,
                            comment_types,
                            nav_type,
                            tag_type,
                            xhtml_prefixes,
                            stop_at_table_tags=True,
                        )
                    )
                    colspan = _parse_span_attr(cell, "colspan")
                    rowspan = _parse_span_attr(cell, "rowspan")
                    if total_cells + len(expanded) + colspan > _MAX_TABLE_CELLS:
                        colspan = 1
                        rowspan = 1
                    for _ in range(colspan):
                        if col_idx >= _MAX_TABLE_COLS:
                            break
                        if col_idx in pending_spans:
                            rem, val = pending_spans[col_idx]
                            expanded.append(val)
                            if rem <= 1:
                                del pending_spans[col_idx]
                            else:
                                pending_spans[col_idx] = (rem - 1, val)
                        else:
                            expanded.append(cell_text)
                            if rowspan > 1:
                                pending_spans[col_idx] = (rowspan - 1, cell_text)
                        col_idx += 1

                while col_idx in pending_spans and col_idx < _MAX_TABLE_COLS:
                    rem, val = pending_spans[col_idx]
                    expanded.append(val)
                    if rem <= 1:
                        del pending_spans[col_idx]
                    else:
                        pending_spans[col_idx] = (rem - 1, val)
                    col_idx += 1
                total_cells += len(expanded)
                if any(expanded):
                    rows.append(TableRow(row_number=row_number, cells=tuple(expanded)))

    return caption_text, rows


def parse_html_blocks(
    html_text: str,
    *,
    block_kind: LocatorKind = LocatorKind.HTML_BLOCK,
    table_kind: LocatorKind = LocatorKind.HTML_TABLE,
    page: int | None = None,
    initial_heading: str | None = None,
    fallback_heading: str | None = None,
) -> list[ParsedBlock]:
    """Parse HTML/XHTML text iteratively into heading-aware paragraph and table blocks.

    Heading precedence: ``initial_heading`` (e.g. TOC title) > HTML ``<title>``
    > ``fallback_heading`` (e.g. book title / filename), updated by ``<h1>``–``<h6>``.
    """
    try:
        import bs4
        from bs4 import BeautifulSoup, Comment, Doctype, ProcessingInstruction, Tag
        from bs4.element import NavigableString
    except ImportError as exc:
        raise ParseError(ErrorCode.PARSER_UNAVAILABLE, _INSTALL_HINT) from exc

    comment_types: tuple[type[Any], ...] = (Comment, Doctype, ProcessingInstruction)
    xml_warning = getattr(bs4, "XMLParsedAsHTMLWarning", None)
    with warnings.catch_warnings():
        if xml_warning is not None:
            warnings.filterwarnings("ignore", category=xml_warning)
        soup = BeautifulSoup(html_text, "html.parser")

    xhtml_prefixes = _collect_xhtml_prefixes(soup, Tag)

    # Remove non-head skip tags (script, style, noscript, template, svg) BEFORE picking <title>
    # so e.g. <svg><title> cannot hijack the document title.
    to_remove: list[Any] = []
    for tag in soup.find_all(True):
        if isinstance(tag, Tag) and _local_name(tag.name, xhtml_prefixes) in _SKIP_TAGS:
            to_remove.append(tag)
    for unwanted in to_remove:
        if unwanted.parent is not None:
            unwanted.decompose()

    # Prefer <head><title> over any stray <title> in the document.
    head_tag: Any = None
    for tag in soup.find_all(True):
        if isinstance(tag, Tag) and _local_name(tag.name, xhtml_prefixes) == "head":
            head_tag = tag
            break

    title_tag: Any = None
    if head_tag is not None:
        for tag in head_tag.find_all(True):
            if isinstance(tag, Tag) and _local_name(tag.name, xhtml_prefixes) == "title":
                title_tag = tag
                break
    if title_tag is None:
        for tag in soup.find_all(True):
            if isinstance(tag, Tag) and _local_name(tag.name, xhtml_prefixes) == "title":
                title_tag = tag
                break

    title_heading = (
        _collapse_ws(
            _extract_inline_text(title_tag, comment_types, NavigableString, Tag, xhtml_prefixes)
        )
        if isinstance(title_tag, Tag)
        else ""
    )
    current_heading: str | None = (
        (_collapse_ws(initial_heading) if initial_heading else "")
        or title_heading
        or (_collapse_ws(fallback_heading) if fallback_heading else "")
        or None
    )

    # Remove only metadata tags (<title>, <meta>, <link>, <base>), NOT <head> itself,
    # so content nested under an unclosed <head> is still preserved and traversed.
    meta_remove: list[Any] = []
    for tag in soup.find_all(True):
        if isinstance(tag, Tag) and _local_name(tag.name, xhtml_prefixes) in _META_TAGS:
            meta_remove.append(tag)
    for unwanted in meta_remove:
        if unwanted.parent is not None:
            unwanted.decompose()

    # Traverse from soup so unclosed <head> body content preceding <body> is never dropped.
    root = soup
    has_block_ancestors = _collect_block_ancestors(root, Tag, xhtml_prefixes)
    blocks: list[ParsedBlock] = []
    para_index = 0
    table_index = 0
    inline_buf: list[str] = []

    def emit_block(text: str, *, preserve_lines: bool = False) -> None:
        nonlocal para_index
        final = text if preserve_lines else _collapse_ws(text)
        if not final:
            return
        blocks.append(
            ParsedBlock(
                text=final,
                locator=Locator(
                    kind=block_kind,
                    page=page,
                    paragraph=para_index,
                    heading=current_heading,
                ),
                heading=current_heading,
            )
        )
        para_index += 1

    def flush_inline() -> None:
        if not inline_buf:
            return
        emit_block("".join(inline_buf))
        inline_buf.clear()

    # Iterative DOM walk: ("node", child) or ("flush", None) sentinel after container exit.
    stack: list[tuple[str, Any]] = [("flush", None)]
    for child in reversed(list(root.children)):
        stack.append(("node", child))

    while stack:
        action, child = stack.pop()
        if action == "flush":
            flush_inline()
            continue
        if isinstance(child, comment_types):
            continue
        if isinstance(child, NavigableString):
            text_str = str(child)
            if text_str:
                inline_buf.append(text_str)
            continue
        if not isinstance(child, Tag):
            continue

        name = _local_name(child.name, xhtml_prefixes)
        if name in _SKIP_TAGS or name in _META_TAGS:
            continue
        if name == "br":
            inline_buf.append(" ")
            continue
        if name == "hr":
            flush_inline()
            continue
        if name in _HEADING_TAGS:
            flush_inline()
            heading_text = _collapse_ws(
                _extract_inline_text(child, comment_types, NavigableString, Tag, xhtml_prefixes)
            )
            if heading_text:
                current_heading = heading_text
                emit_block(heading_text)
            continue
        if name == "table":
            flush_inline()
            caption_text, rows = _extract_table_content(
                child, comment_types, NavigableString, Tag, xhtml_prefixes
            )
            if rows:
                table_heading = caption_text or current_heading
                blocks.append(
                    ParsedBlock(
                        text="\n".join(row.text for row in rows),
                        locator=Locator(
                            kind=table_kind,
                            page=page,
                            table=table_index,
                            heading=table_heading,
                        ),
                        heading=table_heading,
                        rows=tuple(rows),
                    )
                )
                table_index += 1
            continue
        if name == "pre":
            flush_inline()
            raw = _extract_pre_text(child, comment_types, NavigableString, Tag, xhtml_prefixes)
            if raw.strip():
                emit_block(raw, preserve_lines=True)
            continue
        if name in ("textarea", "iframe"):
            piece = _extract_inline_text(
                child, comment_types, NavigableString, Tag, xhtml_prefixes
            )
            if piece:
                inline_buf.append(" ")
                inline_buf.append(piece)
                inline_buf.append(" ")
            continue
        if name in _BLOCK_TAGS:
            flush_inline()
            if id(child) not in has_block_ancestors:
                emit_block(
                    _extract_inline_text(
                        child, comment_types, NavigableString, Tag, xhtml_prefixes
                    )
                )
            else:
                stack.append(("flush", None))
                for sub in reversed(list(child.children)):
                    stack.append(("node", sub))
            continue

        # Pure inline tag (span, a, strong, em, code, etc.):
        if id(child) not in has_block_ancestors:
            piece = _extract_inline_text(
                child, comment_types, NavigableString, Tag, xhtml_prefixes
            )
            if piece:
                inline_buf.append(piece)
        else:
            flush_inline()
            stack.append(("flush", None))
            for sub in reversed(list(child.children)):
                stack.append(("node", sub))

    flush_inline()
    return blocks


class HtmlParser:
    """Parse HTML/HTM documents into heading-aware paragraph and table blocks."""

    extensions: tuple[str, ...] = ("html", "htm")

    def check_capability(self, kind: str) -> ParserCapability:
        if importlib.util.find_spec("bs4") is None:
            return ParserCapability(
                kind=kind,
                available=False,
                diagnostic=_INSTALL_HINT,
            )
        return ParserCapability(kind=kind, available=True)

    def parse(
        self,
        data: bytes,
        options: ParseOptions,
        *,
        kind: str = "html",
        source_name: str = "",
    ) -> ParsedDocument:
        if len(data) > options.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        if importlib.util.find_spec("bs4") is None:
            raise ParseError(ErrorCode.PARSER_UNAVAILABLE, _INSTALL_HINT)

        normalized_kind = kind.lower().lstrip(".")
        html_text, encoding = decode_html(data, options)
        blocks = parse_html_blocks(html_text)
        return ParsedDocument(
            blocks=blocks,
            source_name=source_name,
            format=normalized_kind,
            diagnostics=[f"decoded as {encoding}"],
        )


__all__ = ["HtmlParser", "decode_html", "parse_html_blocks"]
