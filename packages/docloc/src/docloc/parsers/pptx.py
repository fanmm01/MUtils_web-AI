"""PowerPoint (.pptx) presentation parsing via python-pptx."""

from __future__ import annotations

import importlib.util
import io
from collections.abc import Iterable
from typing import Any

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument, TableRow
from docloc.parsers.base import (
    FILE_TOO_LARGE_MESSAGE,
    ParseOptions,
    ParserCapability,
    missing_dependency_hint,
    validate_zip_archive,
)

_INSTALL_HINT = missing_dependency_hint("python-pptx")
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _iter_leaf_shapes(shapes: Iterable[Any]) -> Iterable[Any]:
    for shape in shapes:
        nested = getattr(shape, "shapes", None)
        if nested is not None:
            yield from _iter_leaf_shapes(nested)
        else:
            yield shape


def _clean_cell(text: str) -> str:
    return " ".join(text.replace("\x0b", " ").split())


def _clean_text_frame(shape: object) -> str:
    frame = getattr(shape, "text_frame", None)
    if frame is None:
        return ""
    lines: list[str] = []
    for para in frame.paragraphs:
        raw = str(para.text).replace("\x0b", "\n").replace("\r\n", "\n").replace("\r", "\n")
        for sub in raw.split("\n"):
            stripped = sub.strip()
            if stripped:
                lines.append(stripped)
    return "\n".join(lines)


class PptxParser:
    """Parse PowerPoint (.pptx) slides into located text and table blocks."""

    extensions: tuple[str, ...] = ("pptx",)

    def check_capability(self, kind: str) -> ParserCapability:
        if importlib.util.find_spec("pptx") is None:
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
        kind: str = "pptx",
        source_name: str = "",
    ) -> ParsedDocument:
        if len(data) > options.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        if data.startswith(_OLE2_MAGIC):
            raise ParseError(
                ErrorCode.ENCRYPTED_DOCUMENT,
                "PowerPoint presentation is encrypted or stored in an unsupported binary container",
            )

        try:
            from pptx import Presentation
        except ImportError as exc:
            raise ParseError(ErrorCode.PARSER_UNAVAILABLE, _INSTALL_HINT) from exc

        validate_zip_archive(data, options, reject_xml_dtd=True, archive_label="PPTX")

        try:
            presentation = Presentation(io.BytesIO(data))
            blocks: list[ParsedBlock] = []
            slide_count = 0

            for slide_number, slide in enumerate(presentation.slides, start=1):
                slide_count = slide_number
                title_shape = slide.shapes.title
                title_text = (
                    " ".join(str(title_shape.text).split()) if title_shape is not None else ""
                )
                heading = title_text or f"Slide {slide_number}"

                text_buffer: list[str] = []
                table_index = 0

                def flush_text(
                    buf: list[str] = text_buffer,
                    page_num: int = slide_number,
                    slide_heading: str = heading,
                ) -> None:
                    if not buf:
                        return
                    blocks.append(
                        ParsedBlock(
                            text="\n\n".join(buf),
                            locator=Locator(
                                kind=LocatorKind.SLIDE_PAGE,
                                page=page_num,
                                heading=slide_heading,
                            ),
                            heading=slide_heading,
                        )
                    )
                    buf.clear()

                for shape in _iter_leaf_shapes(slide.shapes):
                    if getattr(shape, "has_table", False):
                        flush_text()
                        table = shape.table
                        rows: list[TableRow] = []
                        for row_number, row in enumerate(table.rows, start=1):
                            cells = tuple(_clean_cell(str(cell.text)) for cell in row.cells)
                            if any(cells):
                                rows.append(TableRow(row_number=row_number, cells=cells))
                        if rows:
                            blocks.append(
                                ParsedBlock(
                                    text="\n".join(item.text for item in rows),
                                    locator=Locator(
                                        kind=LocatorKind.SLIDE_TABLE,
                                        page=slide_number,
                                        table=table_index,
                                        heading=heading,
                                    ),
                                    heading=heading,
                                    rows=tuple(rows),
                                )
                            )
                            table_index += 1
                    elif getattr(shape, "has_text_frame", False):
                        cleaned = _clean_text_frame(shape)
                        if cleaned:
                            text_buffer.append(cleaned)

                if slide.has_notes_slide:
                    notes_frame = slide.notes_slide.notes_text_frame
                    if notes_frame is not None:
                        notes_text = "\n".join(
                            line.strip()
                            for line in str(notes_frame.text).splitlines()
                            if line.strip()
                        )
                        if notes_text:
                            text_buffer.append(f"Notes:\n{notes_text}")

                flush_text()

            return ParsedDocument(
                blocks=blocks,
                source_name=source_name,
                format="pptx",
                diagnostics=[f"{slide_count} slide(s) read"],
            )
        except ParseError:
            raise
        except Exception as exc:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT,
                "PowerPoint presentation could not be opened",
            ) from exc


__all__ = ["PptxParser"]
