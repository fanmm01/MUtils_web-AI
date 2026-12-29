"""Search representations for immutable source passages."""

from __future__ import annotations

import re

from .knowledge import Chunk, LocatorKind

CONTEXTUAL_KEYWORD_PROFILE = "zh-bm25-context-v2"
# Kept in exact parity with docloc.models.ATX_HEADING_RE and MAX_HEADING_CHARS
# because qa-contracts has no dependency on docloc (see tests/contracts/test_schemas.py).
_ATX_HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_MAX_HEADING_CHARS = 256
_SYNTHETIC_HEADING = re.compile(r"^(?:table|slide)\s+\d+$", re.IGNORECASE)
_PROSE_HEADING_KINDS = frozenset({
    LocatorKind.MARKDOWN_LINES,
    LocatorKind.HTML_BLOCK,
    LocatorKind.EPUB_SECTION,
    LocatorKind.HELP_TOPIC,
    LocatorKind.WORD_PARAGRAPH,
})


def _heading_text(line: str) -> str | None:
    match = _ATX_HEADING.fullmatch(line.strip())
    return match[1].strip() if match else None


def _is_synthetic_heading(heading: str) -> bool:
    return _SYNTHETIC_HEADING.fullmatch(heading.strip()) is not None


def _standalone_heading(chunk: Chunk) -> str | None:
    if chunk.locator.kind == LocatorKind.MARKDOWN_LINES:
        heading = _heading_text(chunk.text)
    elif chunk.locator.kind in _PROSE_HEADING_KINDS:
        candidate = chunk.text.strip()
        heading = candidate if candidate and "\n" not in candidate else None
    else:
        return None
    if (
        heading
        and heading == chunk.locator.heading
        and len(heading) <= _MAX_HEADING_CHARS
        and not _is_synthetic_heading(heading)
    ):
        return heading
    return None


def indexed_passages(chunks: list[Chunk]) -> list[Chunk]:
    """Use the following passage when it already carries the heading as context."""
    by_position = {(chunk.revision_id, chunk.ordinal): chunk for chunk in chunks}
    passages = []
    for chunk in chunks:
        heading = _standalone_heading(chunk)
        if heading is not None:
            following = by_position.get((chunk.revision_id, chunk.ordinal + 1))
            if (
                following is not None
                and following.locator.kind == chunk.locator.kind
                and following.locator.page == chunk.locator.page
                and following.locator.heading == heading
                and _standalone_heading(following) is None
                and (
                    chunk.locator.kind != LocatorKind.MARKDOWN_LINES
                    or _heading_text(following.text.split("\n", 1)[0]) is None
                )
            ):
                continue
        passages.append(chunk)
    return passages


def passage_search_text(chunk: Chunk) -> str:
    """Make an original section label available to the keyword and vector indexes."""
    heading = chunk.locator.heading
    if (
        not heading
        or not heading.strip()
        or chunk.locator.kind == LocatorKind.QA_FIELDS
        or _is_synthetic_heading(heading)
    ):
        return chunk.text
    # A parser block can start with a heading followed by its body.
    first_line = chunk.text.split("\n", 1)[0].strip()
    if first_line == heading or _heading_text(first_line) == heading:
        return chunk.text
    return f"{heading[:_MAX_HEADING_CHARS]}\n{chunk.text}"
