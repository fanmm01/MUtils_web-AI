"""Search representations for immutable source passages."""

from __future__ import annotations

import re

from .knowledge import Chunk, LocatorKind

CONTEXTUAL_KEYWORD_PROFILE = "zh-bm25-context-v2"
_ATX_HEADING = re.compile(r"#{1,6}[ \t]+(.+)")
_MAX_HEADING_CHARS = 256


def _heading_text(line: str) -> str | None:
    match = _ATX_HEADING.fullmatch(line.strip())
    return match[1].strip() if match else None


def indexed_passages(chunks: list[Chunk]) -> list[Chunk]:
    """Use the following passage when it already carries the heading as context."""
    by_position = {(chunk.revision_id, chunk.ordinal): chunk for chunk in chunks}
    passages = []
    for chunk in chunks:
        heading = (
            _heading_text(chunk.text) if chunk.locator.kind == LocatorKind.MARKDOWN_LINES else None
        )
        if heading and heading == chunk.locator.heading and len(heading) <= _MAX_HEADING_CHARS:
            following = by_position.get((chunk.revision_id, chunk.ordinal + 1))
            if (
                following is not None
                and following.locator.kind == LocatorKind.MARKDOWN_LINES
                and following.locator.heading == heading
                and _heading_text(following.text.split("\n", 1)[0]) is None
            ):
                continue
        passages.append(chunk)
    return passages


def passage_search_text(chunk: Chunk) -> str:
    """Make an original section label available to the keyword and vector indexes."""
    heading = chunk.locator.heading
    if chunk.locator.kind != LocatorKind.MARKDOWN_LINES or not heading:
        return chunk.text
    # A parser block can start with a heading followed by its body.
    if _heading_text(chunk.text.split("\n", 1)[0]) == heading:
        return chunk.text
    return f"{heading[:_MAX_HEADING_CHARS]}\n{chunk.text}"
