"""XLSX workbook parsing for docloc."""

from __future__ import annotations

import contextlib
import importlib.util
import io
from collections.abc import Sequence
from itertools import groupby

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument, TableRow
from docloc.parsers.base import ParseOptions, ParserCapability

__all__ = ["XlsxParser", "col_letter"]

_INSTALL_HINT = "openpyxl is not installed; install the docloc[xlsx] extra"


def col_letter(index: int) -> str:
    """Convert a zero-based column index to Excel column letters."""
    if index < 0:
        raise ValueError("column index must be non-negative")

    letters = ""
    number = index + 1
    while number:
        number, remainder = divmod(number - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def format_row_ranges(rows: Sequence[TableRow], last_col: str) -> str:
    """Render the source rows as a union of contiguous Excel ranges."""
    ranges: list[str] = []
    for _, group in groupby(enumerate(rows), key=lambda item: item[1].row_number - item[0]):
        numbers = [row.row_number for _, row in group]
        ranges.append(f"A{numbers[0]}:{last_col}{numbers[-1]}")
    return ",".join(ranges)


class XlsxParser:
    """Parse XLSX workbooks into one table block per populated worksheet."""

    extensions: tuple[str, ...] = ("xlsx",)

    def check_capability(self, kind: str) -> ParserCapability:
        """Report whether openpyxl is available for XLSX parsing."""
        if importlib.util.find_spec("openpyxl") is None:
            return ParserCapability(
                kind=kind,
                available=False,
                diagnostic=_INSTALL_HINT,
                extra="xlsx",
            )
        return ParserCapability(kind=kind, available=True, extra="xlsx")

    def parse(
        self,
        data: bytes,
        options: ParseOptions,
        *,
        kind: str = "xlsx",
        source_name: str = "",
    ) -> ParsedDocument:
        """Parse an XLSX workbook and return populated worksheet blocks."""
        if len(data) > options.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, "file exceeds the configured size limit")

        try:
            from openpyxl import load_workbook
        except ImportError as exc:
            raise ParseError(ErrorCode.PARSER_UNAVAILABLE, _INSTALL_HINT) from exc

        workbook = None
        try:
            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            blocks: list[ParsedBlock] = []
            for sheet in workbook.worksheets:
                populated_rows: list[TableRow] = []
                for row_number, values in enumerate(sheet.iter_rows(values_only=True), start=1):
                    cells = tuple(
                        "" if value is None else str(value).replace("\r\n", " ").replace("\n", " ")
                        for value in values
                    )
                    if any(cell.strip() for cell in cells):
                        populated_rows.append(TableRow(row_number=row_number, cells=cells))

                if not populated_rows:
                    continue

                width = max(1, max(len(row.cells) for row in populated_rows))
                cell_range = format_row_ranges(populated_rows, col_letter(width - 1))
                text = "\n".join(row.text for row in populated_rows)
                blocks.append(
                    ParsedBlock(
                        text=text,
                        locator=Locator(
                            kind=LocatorKind.EXCEL_RANGE,
                            sheet=sheet.title,
                            cell_range=cell_range,
                            heading=sheet.title,
                        ),
                        heading=sheet.title,
                        rows=tuple(populated_rows),
                    )
                )

            return ParsedDocument(
                blocks=blocks,
                source_name=source_name,
                format="xlsx",
                diagnostics=["read cached cell values"],
            )
        except ParseError:
            raise
        except Exception as exc:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT,
                "Excel workbook could not be opened",
            ) from exc
        finally:
            if workbook is not None:
                with contextlib.suppress(Exception):
                    workbook.close()
