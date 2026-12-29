"""XLSX workbook parsing for docloc."""

from __future__ import annotations

import contextlib
import importlib.util
import io
from collections.abc import Sequence
from itertools import groupby

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument, TableRow
from docloc.parsers.base import (
    FILE_TOO_LARGE_MESSAGE,
    ParseOptions,
    ParserCapability,
    compute_decompression_limit,
    missing_dependency_hint,
    validate_zip_archive,
)

_INSTALL_HINT = missing_dependency_hint("openpyxl")
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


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
            )
        return ParserCapability(kind=kind, available=True)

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
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        if data.startswith(_OLE2_MAGIC):
            raise ParseError(
                ErrorCode.ENCRYPTED_DOCUMENT,
                "Excel workbook is encrypted or stored in an unsupported binary container",
            )

        try:
            from openpyxl import load_workbook
        except ImportError as exc:
            raise ParseError(ErrorCode.PARSER_UNAVAILABLE, _INSTALL_HINT) from exc

        validate_zip_archive(data, options, reject_xml_dtd=True, archive_label="XLSX")

        workbook = None
        max_cells = max(1, compute_decompression_limit(options.max_bytes, len(data)) // 4)
        visited_cells = 0
        completed_grid_cells = 0
        try:
            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            blocks: list[ParsedBlock] = []
            for sheet_idx, sheet in enumerate(workbook.worksheets, start=1):
                sheet.reset_dimensions()
                populated_rows: list[TableRow] = []
                sheet_max_width = 0
                last_row_number = 0
                for row_number, values in enumerate(sheet.iter_rows(values_only=True), start=1):
                    last_row_number = row_number
                    row_width = len(values)
                    if row_width > sheet_max_width:
                        sheet_max_width = row_width
                    visited_cells += max(1, row_width)
                    if (
                        visited_cells > max_cells
                        or completed_grid_cells + row_number * sheet_max_width > max_cells
                    ):
                        raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
                    if not row_width:
                        continue
                    cells = tuple(
                        ""
                        if value is None
                        else str(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
                        for value in values
                    )
                    if any(cell.strip() for cell in cells):
                        populated_rows.append(TableRow(row_number=row_number, cells=cells))
                completed_grid_cells += last_row_number * sheet_max_width

                if not populated_rows:
                    continue

                sheet_name = (sheet.title or "").strip() or f"Sheet {sheet_idx}"
                width = max(1, max(len(row.cells) for row in populated_rows))
                cell_range = format_row_ranges(populated_rows, col_letter(width - 1))
                text = "\n".join(row.text for row in populated_rows)
                blocks.append(
                    ParsedBlock(
                        text=text,
                        locator=Locator(
                            kind=LocatorKind.EXCEL_RANGE,
                            sheet=sheet_name,
                            cell_range=cell_range,
                            heading=sheet_name,
                        ),
                        heading=sheet_name,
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


__all__ = ["XlsxParser", "col_letter", "format_row_ranges"]
