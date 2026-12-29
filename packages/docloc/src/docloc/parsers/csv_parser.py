"""CSV and TSV tabular parsing for docloc (standard library only)."""

from __future__ import annotations

import csv
import io
from pathlib import Path

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument, TableRow
from docloc.parsers.base import FILE_TOO_LARGE_MESSAGE, ParseOptions, ParserCapability
from docloc.parsers.text import decode_text
from docloc.parsers.xlsx import col_letter, format_row_ranges


class CsvParser:
    """Parse delimited CSV/TSV files into one located table block."""

    extensions: tuple[str, ...] = ("csv", "tsv")

    def check_capability(self, kind: str) -> ParserCapability:
        return ParserCapability(kind=kind, available=True)

    def parse(
        self,
        data: bytes,
        options: ParseOptions,
        *,
        kind: str = "csv",
        source_name: str = "",
    ) -> ParsedDocument:
        if len(data) > options.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        normalized_kind = kind.lower().lstrip(".")
        delimiter = "\t" if normalized_kind == "tsv" else ","
        text, encoding = decode_text(data, options)
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")

        if not normalized.strip():
            return ParsedDocument(
                blocks=[],
                source_name=source_name,
                format=normalized_kind,
                diagnostics=[f"decoded as {encoding}"],
            )

        populated_rows: list[TableRow] = []
        stream = io.StringIO(normalized, newline="")
        if normalized_kind == "tsv":
            reader = csv.reader(stream, delimiter=delimiter, quoting=csv.QUOTE_NONE)
        else:
            reader = csv.reader(stream, delimiter=delimiter, strict=True)
        try:
            while True:
                prev_line = reader.line_num
                raw_row = next(reader, None)
                if raw_row is None:
                    break
                row_number = prev_line + 1
                cells = tuple(
                    cell.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
                    for cell in raw_row
                )
                if any(cell.strip() for cell in cells):
                    populated_rows.append(TableRow(row_number=row_number, cells=cells))
        except csv.Error as exc:
            if "field larger than field limit" in str(exc).lower():
                limit = csv.field_size_limit()
                raise ParseError(
                    ErrorCode.FILE_TOO_LARGE,
                    f"{normalized_kind.upper()} field exceeds the {limit}-byte "
                    "parser field size limit",
                ) from exc
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT,
                f"{normalized_kind.upper()} file could not be parsed",
            ) from exc

        blocks: list[ParsedBlock] = []
        if populated_rows:
            sheet_label = (
                Path(source_name).stem.strip() if source_name else ""
            ) or normalized_kind.upper()
            width = max(1, max(len(row.cells) for row in populated_rows))
            cell_range = format_row_ranges(populated_rows, col_letter(width - 1))
            blocks.append(
                ParsedBlock(
                    text="\n".join(row.text for row in populated_rows),
                    locator=Locator(
                        kind=LocatorKind.EXCEL_RANGE,
                        sheet=sheet_label,
                        cell_range=cell_range,
                        heading=sheet_label,
                    ),
                    heading=sheet_label,
                    rows=tuple(populated_rows),
                )
            )

        return ParsedDocument(
            blocks=blocks,
            source_name=source_name,
            format=normalized_kind,
            diagnostics=[f"decoded as {encoding}"],
        )


__all__ = ["CsvParser"]
