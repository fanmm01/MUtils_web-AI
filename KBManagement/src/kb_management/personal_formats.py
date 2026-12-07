"""Personal document formats normalized into the existing docloc contract."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass

import yaml

from docloc.parsers.text import TextParser as DoclocTextParser
from qa_contracts.knowledge import Locator, ParsedBlock, ParsedDocument

CODE_LANGUAGES = {
    "py": "python", "ts": "typescript", "tsx": "tsx", "js": "javascript", "jsx": "jsx",
    "go": "go", "rs": "rust", "java": "java", "c": "c", "cpp": "cpp", "h": "c",
    "json": "json", "yaml": "yaml", "yml": "yaml", "toml": "toml", "sql": "sql",
    "sh": "bash", "ps1": "powershell",
}

_BACKTICK = chr(96)
_FENCE = re.compile(r"^ {0,3}(~{3,}|" + _BACKTICK + r"{3,})(.*)$")
_WIKI = re.compile(r"!?\[\[([^\]\n|]+)(?:\|([^\]\n]+))?\]\]")


def split_frontmatter(text: str) -> tuple[dict, int, list[str]]:
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, 0, lines
    for index, line in enumerate(lines[1:256], start=1):
        if line.strip() not in {"---", "..."}:
            continue
        header = "\n".join(lines[1:index])
        if len(header) > 16384:
            break
        try:
            value = yaml.safe_load(header)
        except (yaml.YAMLError, RecursionError, ValueError):
            return {}, 0, lines
        if value is None or isinstance(value, dict):
            return value or {}, index + 1, lines
        break
    return {}, 0, lines


def _normalize_links(lines: list[str]) -> list[str]:
    result = []
    fence: str | None = None
    for line in lines:
        mark = _FENCE.match(line)
        if mark is not None:
            marker, tail = mark.groups()
            if fence is None:
                fence = marker
            elif marker.startswith(fence) and not tail.strip():
                fence = None
            result.append(line)
        elif fence is None:
            inline_code = r"(" + _BACKTICK + r"+[^" + _BACKTICK + r"]*" + _BACKTICK + r"+)"
            parts = re.split(inline_code, line)
            result.append("".join(
                part if part.startswith(_BACKTICK) else _WIKI.sub(
                    lambda match: match.group(2) or match.group(1), part
                )
                for part in parts
            ))
        else:
            result.append(line)
    return result


def markdown_document(text: str) -> ParsedDocument:
    metadata, offset, lines = split_frontmatter(text)
    title = metadata.get("title")
    title = title if isinstance(title, str) else None
    tags = metadata.get("tags")
    if isinstance(tags, str):
        tags = [part for part in re.split(r"[,\s]+", tags) if part]
    kept = {key: metadata[key] for key in ("title", "source_url") if isinstance(
        metadata.get(key), str
    )}
    if isinstance(tags, list):
        kept["tags"] = [tag for tag in tags if isinstance(tag, str)]
    fetched = metadata.get("fetched_at")
    if isinstance(fetched, str):
        kept["fetched_at"] = fetched
    body = _normalize_links(lines[offset:])
    reading = "\n".join([*[""] * offset, *body])
    blocks = DoclocTextParser._line_blocks(reading, is_markdown=True)
    return ParsedDocument(
        blocks=[
            ParsedBlock(
                text=block.text,
                locator=Locator(
                    kind="markdown_lines", start_line=block.locator.start_line,
                    end_line=block.locator.end_line, heading=block.heading or title,
                ),
                heading=block.heading or title,
            )
            for block in blocks
        ],
        reading_text=reading, reading_format="markdown", metadata=kept,
    )


def csv_document(text: str) -> ParsedDocument:
    lines = text.splitlines()
    parsed = csv.reader(io.StringIO(text, newline=""), strict=True)
    blocks = []
    header = next(parsed, None)
    if header is None or not any(header):
        return ParsedDocument()
    start = parsed.line_num + 1
    count = 0
    heading = " | ".join(header)[:360]

    def block(end: int) -> ParsedBlock:
        return ParsedBlock(
            text="\n".join(lines[start - 1:end]),
            locator=Locator(kind="text_lines", start_line=start, end_line=end, heading=heading),
            heading=heading,
        )

    for _row in parsed:
        count += 1
        if count == 8:
            blocks.append(block(parsed.line_num))
            count = 0
            start = parsed.line_num + 1
    if count:
        blocks.append(block(parsed.line_num))
    if not blocks:
        blocks.append(ParsedBlock(
            text="\n".join(lines[:parsed.line_num]),
            locator=Locator(kind="text_lines", start_line=1, end_line=parsed.line_num),
        ))
    return ParsedDocument(blocks=blocks, reading_text=text, reading_format="text")


def code_document(text: str, kind: str) -> ParsedDocument:
    blocks = []
    lines = text.split("\n")
    for start in range(0, len(lines), 30):
        window = lines[start:start + 30]
        while window and not window[-1].strip():
            window.pop()
        if any(line.strip() for line in window):
            blocks.append(ParsedBlock(
                text="\n".join(window),
                locator=Locator(
                    kind="text_lines", start_line=start + 1, end_line=start + len(window),
                ),
            ))
    fence = _BACKTICK * max(
        3, 1 + max((len(run) for run in re.findall(_BACKTICK + "+", text)), default=0),
    )
    return ParsedDocument(
        blocks=blocks, reading_text=f"{fence}{CODE_LANGUAGES[kind]}\n{text}\n{fence}\n",
        reading_format="markdown",
    )


def pptx_document(data: bytes) -> ParsedDocument:
    from pptx import Presentation

    presentation = Presentation(io.BytesIO(data))
    blocks = []
    reading = []
    for number, slide in enumerate(presentation.slides, 1):
        title_shape = slide.shapes.title
        title = " ".join(title_shape.text.split()) if title_shape is not None else ""
        heading = f"幻灯片 {number}" + (f" · {title}" if title else "")
        texts = [shape.text.strip() for shape in slide.shapes if shape.has_text_frame]
        for shape in slide.shapes:
            if shape.has_table:
                texts.extend(
                    " | ".join(cell.text for cell in row.cells) for row in shape.table.rows
                )
        if slide.has_notes_slide and (notes := slide.notes_slide.notes_text_frame) is not None:
            if notes.text.strip():
                texts.append("备注\n" + notes.text.strip())
        body = "\n\n".join(text for text in texts if text)
        if body:
            reading.append(f"## {heading}\n\n{body}")
            blocks.append(ParsedBlock(
                text=body, heading=heading,
                locator=Locator(kind="slide_page", page=number, heading=heading),
            ))
    return ParsedDocument(
        blocks=blocks, reading_text="\n\n".join(reading), reading_format="markdown",
    )


@dataclass(frozen=True)
class Article:
    title: str
    markdown: str


def extract_article(data: bytes, url: str | None = None) -> Article | None:
    from trafilatura import extract

    extracted = extract(
        data, url=url, output_format="markdown", with_metadata=True, include_comments=False,
    )
    if not extracted:
        return None
    metadata, offset, lines = split_frontmatter(extracted)
    body = "\n".join(lines[offset:]).strip()
    if not body:
        return None
    label = metadata.get("title")
    title = " ".join(label.split())[:400] if isinstance(label, str) else ""
    return Article(title, body)
