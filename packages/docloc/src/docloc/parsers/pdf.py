from __future__ import annotations

import importlib.util
import io

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument
from docloc.parsers.base import OCRHook, ParseOptions, ParserCapability

__all__ = ["PdfParser"]

_INSTALL_HINT = "pypdf is not installed; install the docloc[pdf] extra"


def _size_limit(options: ParseOptions) -> int | None:
    for name in ("max_bytes", "max_file_size", "max_size", "max_size_bytes"):
        value = getattr(options, name, None)
        if value is not None:
            return int(value)
    return None


def _validated_ocr_blocks(
    blocks: list[ParsedBlock], requested_pages: list[int]
) -> dict[int, ParsedBlock]:
    requested = set(requested_pages)
    by_page: dict[int, ParsedBlock] = {}
    for block in blocks:
        page = block.locator.page
        if (
            block.locator.kind != LocatorKind.PDF_PAGE
            or type(page) is not int
            or page not in requested
        ):
            raise ParseError(ErrorCode.OCR_FAILED, "OCR hook returned an invalid page locator")
        if page in by_page:
            raise ParseError(ErrorCode.OCR_FAILED, f"OCR hook returned page {page} more than once")
        by_page[page] = block
    return {page: block for page, block in by_page.items() if block.text.strip()}


class PdfParser:
    extensions: tuple[str, ...] = ("pdf",)

    def __init__(self, ocr_hook: OCRHook | None = None) -> None:
        self._ocr_hook = ocr_hook

    def check_capability(self, kind: str) -> ParserCapability:
        available = importlib.util.find_spec("pypdf") is not None
        if not available:
            return ParserCapability(
                kind=kind,
                available=False,
                diagnostic=_INSTALL_HINT,
                extra="pdf",
            )
        return ParserCapability(kind=kind, available=True, extra="pdf")

    def parse(
        self,
        data: bytes,
        options: ParseOptions,
        *,
        kind: str = "pdf",
        source_name: str = "",
    ) -> ParsedDocument:
        limit = _size_limit(options)
        if limit is not None and len(data) > limit:
            raise ParseError(
                ErrorCode.FILE_TOO_LARGE,
                f"PDF is too large: {len(data)} bytes exceeds limit of {limit} bytes",
            )

        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise ParseError(ErrorCode.PARSER_UNAVAILABLE, _INSTALL_HINT) from exc

        pages: list[ParsedBlock] = []
        empty_pages: list[int] = []
        diagnostics: list[str] = []

        try:
            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted:
                password = getattr(options, "pdf_password", None) or ""
                try:
                    decrypted = reader.decrypt(password)
                except Exception as exc:
                    raise ParseError(
                        ErrorCode.ENCRYPTED_DOCUMENT,
                        "the PDF is encrypted and the password was not accepted",
                    ) from exc
                if not decrypted:
                    raise ParseError(
                        ErrorCode.ENCRYPTED_DOCUMENT,
                        "the PDF is encrypted and the password was not accepted",
                    )

            for number, page in enumerate(reader.pages, start=1):
                text = (page.extract_text() or "").strip()
                if text:
                    pages.append(
                        ParsedBlock(
                            text=text,
                            locator=Locator(kind=LocatorKind.PDF_PAGE, page=number),
                        )
                    )
                else:
                    empty_pages.append(number)
        except ParseError:
            raise
        except Exception as exc:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT,
                f"failed to read PDF: {exc}",
            ) from exc

        diagnostics.append(f"{len(reader.pages)} page(s) read")
        unresolved_pages = list(empty_pages)

        if empty_pages:
            diagnostics.append(f"{len(empty_pages)} page(s) have no text layer")

        if empty_pages and self._ocr_hook is not None:
            had_native_pages = bool(pages)
            try:
                resolved_blocks = _validated_ocr_blocks(
                    self._ocr_hook.extract_pages(data, list(empty_pages), options), empty_pages
                )
            except ParseError as exc:
                if not had_native_pages:
                    raise
                diagnostics.append(f"{exc.code.value}: {exc.message}")
            except Exception as exc:
                if not had_native_pages:
                    raise ParseError(
                        ErrorCode.OCR_FAILED,
                        f"OCR failed: {exc}",
                    ) from exc
                diagnostics.append(f"OCR_FAILED: {exc}")
            else:
                pages.extend(resolved_blocks.values())
                pages.sort(key=lambda block: block.locator.page or 0)

                unresolved_pages = [
                    page for page in empty_pages if page not in resolved_blocks
                ]
                diagnostics.append(
                    f"OCR extracted text from {len(resolved_blocks)} page(s)"
                )
                if unresolved_pages:
                    diagnostics.append(
                        f"{len(unresolved_pages)} page(s) yielded no OCR text"
                    )

        if empty_pages and not pages and options.fail_on_ocr_required:
            if self._ocr_hook is None:
                raise ParseError(
                    ErrorCode.OCR_REQUIRED,
                    "the PDF has no text layer; provide an OCRHook or "
                    "set fail_on_ocr_required=False",
                )
            raise ParseError(
                ErrorCode.OCR_FAILED,
                "OCR did not recognize any PDF text",
            )

        return ParsedDocument(
            blocks=pages,
            source_name=source_name,
            format="pdf",
            diagnostics=diagnostics,
            needs_ocr=bool(unresolved_pages),
            empty_pages=unresolved_pages,
        )
