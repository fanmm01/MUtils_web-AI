"""DOCX document parser via python-docx."""

from __future__ import annotations

import importlib.util
import io

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument, TableRow
from docloc.parsers.base import (
    FILE_TOO_LARGE_MESSAGE,
    ParseOptions,
    ParserCapability,
    missing_dependency_hint,
    validate_zip_archive,
)

_INSTALL_HINT = missing_dependency_hint("python-docx")
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class DocxParser:
    """Parse Word ``.docx`` documents into normalized blocks."""

    extensions: tuple[str, ...] = ("docx",)

    def check_capability(self, kind: str) -> ParserCapability:
        """Report whether python-docx is available for DOCX parsing."""
        if importlib.util.find_spec("docx") is None:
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
        kind: str = "docx",
        source_name: str = "",
    ) -> ParsedDocument:
        """Parse DOCX bytes into paragraph and table blocks."""
        if len(data) > options.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        if data.startswith(_OLE2_MAGIC):
            raise ParseError(
                ErrorCode.ENCRYPTED_DOCUMENT,
                "Word document is encrypted or stored in an unsupported binary container",
            )

        try:
            from docx import Document
            from docx.table import Table
            from docx.text.paragraph import Paragraph
        except ImportError as exc:
            raise ParseError(ErrorCode.PARSER_UNAVAILABLE, _INSTALL_HINT) from exc

        validate_zip_archive(data, options, reject_xml_dtd=True, archive_label="DOCX")

        try:
            document = Document(io.BytesIO(data))
            blocks: list[ParsedBlock] = []
            paragraph_index = 0
            table_index = 0
            active_heading: str | None = None

            for item in document.iter_inner_content():
                if isinstance(item, Paragraph):
                    text = item.text.strip()
                    if text:
                        style_name = (
                            item.style.name if item.style is not None else ""
                        ) or ""
                        if style_name.lower().startswith("heading"):
                            active_heading = text
                        blocks.append(
                            ParsedBlock(
                                text=text,
                                locator=Locator(
                                    kind=LocatorKind.WORD_PARAGRAPH,
                                    paragraph=paragraph_index,
                                    heading=active_heading,
                                ),
                                heading=active_heading,
                            )
                        )
                    paragraph_index += 1
                elif isinstance(item, Table):
                    table_rows: list[TableRow] = []
                    for row_number, row in enumerate(item.rows, start=1):
                        cells = tuple(
                            cell.text.strip()
                            .replace("\r\n", " ")
                            .replace("\r", " ")
                            .replace("\n", " ")
                            for cell in row.cells
                        )
                        if any(cells):
                            table_rows.append(
                                TableRow(row_number=row_number, cells=cells)
                            )

                    table_text = "\n".join(record.text for record in table_rows)
                    if table_text:
                        blocks.append(
                            ParsedBlock(
                                text=table_text,
                                locator=Locator(
                                    kind=LocatorKind.WORD_TABLE,
                                    table=table_index,
                                    heading=active_heading,
                                ),
                                heading=active_heading,
                                rows=tuple(table_rows),
                            )
                        )
                        table_index += 1
        except ParseError:
            raise
        except Exception as exc:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT,
                "Word document could not be opened",
            ) from exc

        return ParsedDocument(
            blocks=blocks,
            source_name=source_name,
            format="docx",
            diagnostics=["parsed docx paragraphs and tables"],
        )


__all__ = ["DocxParser"]
