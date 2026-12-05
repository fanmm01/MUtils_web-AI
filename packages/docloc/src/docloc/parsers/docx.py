"""DOCX document parser.

The parser imports :mod:`docx` lazily so that importing this module never requires the
optional ``python-docx`` dependency to be installed.
"""

from __future__ import annotations

import importlib.util
import io

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument, TableRow
from docloc.parsers.base import ParseOptions, ParserCapability

_DOCX_UNAVAILABLE_MESSAGE = (
    "python-docx is not installed; install the docloc[docx] extra"
)


class DocxParser:
    """Parse Word ``.docx`` documents into normalized blocks."""

    extensions: tuple[str, ...] = ("docx",)

    def check_capability(self, kind: str) -> ParserCapability:
        """Report whether the optional python-docx dependency is available."""
        if importlib.util.find_spec("docx") is None:
            return ParserCapability(
                kind=kind,
                available=False,
                diagnostic=_DOCX_UNAVAILABLE_MESSAGE,
                extra="docx",
            )
        return ParserCapability(kind=kind, available=True, extra="docx")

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
            raise ParseError(
                ErrorCode.FILE_TOO_LARGE,
                "file exceeds the configured size limit",
            )

        try:
            from docx import Document
            from docx.table import Table
            from docx.text.paragraph import Paragraph
        except ImportError as exc:
            raise ParseError(
                ErrorCode.PARSER_UNAVAILABLE,
                _DOCX_UNAVAILABLE_MESSAGE,
            ) from exc

        try:
            document = Document(io.BytesIO(data))
        except Exception as exc:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT,
                "Word document could not be opened",
            ) from exc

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
                        cell.text.strip().replace("\r\n", " ").replace("\n", " ")
                        for cell in row.cells
                    )
                    if any(cells):
                        table_rows.append(
                            TableRow(row_number=row_number, cells=cells)
                        )

                table_text = "\n".join(record.text for record in table_rows)
                if table_text:
                    table_heading = active_heading or f"table {table_index + 1}"
                    blocks.append(
                        ParsedBlock(
                            text=table_text,
                            locator=Locator(
                                kind=LocatorKind.WORD_TABLE,
                                table=table_index,
                                heading=table_heading,
                            ),
                            heading=table_heading,
                            rows=tuple(table_rows),
                        )
                    )
                table_index += 1

        return ParsedDocument(
            blocks=blocks,
            source_name=source_name,
            format="docx",
            diagnostics=["parsed docx paragraphs and tables"],
        )


__all__ = ["DocxParser"]
