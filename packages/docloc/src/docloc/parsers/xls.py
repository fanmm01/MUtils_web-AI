"""Legacy binary Excel (.xls) parsing via xlrd."""

from __future__ import annotations

import contextlib
import importlib.util
import math
from typing import Any

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument, TableRow
from docloc.parsers.base import (
    FILE_TOO_LARGE_MESSAGE,
    ParseOptions,
    ParserCapability,
    compute_decompression_limit,
    missing_dependency_hint,
)
from docloc.parsers.xlsx import XlsxParser, col_letter, format_row_ranges

_INSTALL_HINT = missing_dependency_hint("xlrd")
_ZIP_MAGIC = b"PK\x03\x04"


def _format_cell(xlrd_mod: Any, cell_type: int, value: object, datemode: int) -> str:
    empty = getattr(xlrd_mod, "XL_CELL_EMPTY", 0)
    blank = getattr(xlrd_mod, "XL_CELL_BLANK", 6)
    number = getattr(xlrd_mod, "XL_CELL_NUMBER", 2)
    date = getattr(xlrd_mod, "XL_CELL_DATE", 3)
    boolean = getattr(xlrd_mod, "XL_CELL_BOOLEAN", 4)
    error = getattr(xlrd_mod, "XL_CELL_ERROR", 5)

    if cell_type in (empty, blank) or value is None:
        return ""
    if cell_type == number and isinstance(value, int | float):
        if math.isfinite(value) and float(value).is_integer():
            return str(int(value))
        return str(value)
    if cell_type == date and isinstance(value, int | float):
        try:
            dt = xlrd_mod.xldate_as_datetime(value, datemode)
            if dt.hour == 0 and dt.minute == 0 and dt.second == 0 and dt.microsecond == 0:
                return str(dt.date().isoformat())
            return str(dt.isoformat(sep=" "))
        except Exception:
            return str(value)
    if cell_type == boolean:
        return "TRUE" if value else "FALSE"
    if cell_type == error and isinstance(value, int):
        err_map = getattr(xlrd_mod, "error_text_from_code", {})
        return str(err_map.get(value, f"#ERR({value})"))
    return str(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


class XlsParser:
    """Parse legacy Excel 97-2003 (.xls) workbooks without LibreOffice."""

    extensions: tuple[str, ...] = ("xls",)

    def check_capability(self, kind: str) -> ParserCapability:
        if importlib.util.find_spec("xlrd") is None:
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
        kind: str = "xls",
        source_name: str = "",
    ) -> ParsedDocument:
        if len(data) > options.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        if data.startswith(_ZIP_MAGIC):
            doc = XlsxParser().parse(data, options, kind="xlsx", source_name=source_name)
            doc.format = "xls"
            doc.diagnostics.insert(0, "detected OOXML .xlsx content with .xls extension")
            return doc

        try:
            import xlrd
        except ImportError as exc:
            raise ParseError(ErrorCode.PARSER_UNAVAILABLE, _INSTALL_HINT) from exc

        workbook = None
        max_cells = max(1, compute_decompression_limit(options.max_bytes, len(data)) // 4)
        cumulative_cells = 0
        try:
            workbook = xlrd.open_workbook(file_contents=data, on_demand=True, ragged_rows=True)
            blocks: list[ParsedBlock] = []
            for sheet_index in range(workbook.nsheets):
                sheet = workbook.sheet_by_index(sheet_index)
                cumulative_cells += sheet.nrows * sheet.ncols
                if cumulative_cells > max_cells:
                    workbook.unload_sheet(sheet_index)
                    raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
                populated_rows: list[TableRow] = []
                for row_idx in range(sheet.nrows):
                    row_width = sheet.row_len(row_idx)
                    if row_width == 0:
                        continue
                    row_cells = tuple(
                        _format_cell(
                            xlrd,
                            sheet.cell_type(row_idx, col_idx),
                            sheet.cell_value(row_idx, col_idx),
                            workbook.datemode,
                        )
                        for col_idx in range(row_width)
                    )
                    if any(cell.strip() for cell in row_cells):
                        if row_width < sheet.ncols:
                            row_cells = row_cells + ("",) * (sheet.ncols - row_width)
                        populated_rows.append(TableRow(row_number=row_idx + 1, cells=row_cells))
                sheet_name = (sheet.name or "").strip() or f"Sheet {sheet_index + 1}"
                workbook.unload_sheet(sheet_index)

                if not populated_rows:
                    continue

                width = max(1, max(len(row.cells) for row in populated_rows))
                cell_range = format_row_ranges(populated_rows, col_letter(width - 1))
                blocks.append(
                    ParsedBlock(
                        text="\n".join(row.text for row in populated_rows),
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
                format="xls",
                diagnostics=["parsed legacy Excel workbook via xlrd"],
            )
        except ParseError:
            raise
        except Exception as exc:
            message = str(exc).lower()
            if "encrypt" in message or "password" in message:
                raise ParseError(
                    ErrorCode.ENCRYPTED_DOCUMENT,
                    "legacy Excel workbook is encrypted",
                ) from exc
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT,
                "legacy Excel workbook could not be opened",
            ) from exc
        finally:
            if workbook is not None:
                with contextlib.suppress(Exception):
                    workbook.release_resources()


__all__ = ["XlsParser"]
