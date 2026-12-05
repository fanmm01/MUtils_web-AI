"""Parser protocols, options, and capability reporting."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from typing import BinaryIO, Protocol, runtime_checkable

from docloc.errors import ErrorCode, ParseError
from docloc.models import ParsedBlock, ParsedDocument


def read_limited(stream: BinaryIO, max_bytes: int) -> bytes:
    """Read through short reads and consume at most one byte beyond the limit."""
    data = BytesIO()
    while data.tell() <= max_bytes:
        part = stream.read(min(64 * 1024, max_bytes + 1 - data.tell()))
        if part is None:
            raise BlockingIOError("parsing requires a readable blocking stream")
        if not part:
            return data.getvalue()
        data.write(part)
    raise ParseError(ErrorCode.FILE_TOO_LARGE, "file exceeds the configured size limit")


@dataclass(slots=True)
class ParseOptions:
    """Controls safety limits, text decoding, PDF passwords, and OCR behavior."""

    max_bytes: int = 200 * 1024 * 1024
    encoding_fallbacks: tuple[str, ...] = ("utf-8-sig", "utf-8", "gb18030")
    pdf_password: str | None = None
    fail_on_ocr_required: bool = True


@dataclass(frozen=True, slots=True)
class ParserCapability:
    """Honest runtime availability report for one document format."""

    kind: str
    available: bool
    diagnostic: str = ""
    extra: str = ""

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "kind": self.kind,
            "available": self.available,
        }
        if self.diagnostic:
            data["diagnostic"] = self.diagnostic
        if self.extra:
            data["extra"] = self.extra
        return data


@runtime_checkable
class OCRHook(Protocol):
    """Optional extension point for extracting text from image-only PDF pages."""

    def extract_pages(
        self,
        data: bytes,
        page_numbers: list[int],
        options: ParseOptions,
    ) -> list[ParsedBlock]: ...


@runtime_checkable
class FormatParser(Protocol):
    """Protocol implemented by built-in and user-registered format parsers."""

    extensions: tuple[str, ...]

    def check_capability(self, kind: str) -> ParserCapability: ...

    def parse(
        self,
        data: bytes,
        options: ParseOptions,
        *,
        kind: str,
        source_name: str = "",
    ) -> ParsedDocument: ...


__all__ = ["FormatParser", "OCRHook", "ParseOptions", "ParserCapability"]
