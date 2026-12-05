"""Structured, client-safe error types and codes for document parsing and provenance."""

from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    """Machine-readable diagnostic codes emitted on honest parse failures."""

    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
    UNSUPPORTED_ENCODING = "UNSUPPORTED_ENCODING"
    PARSER_UNAVAILABLE = "PARSER_UNAVAILABLE"
    CORRUPT_DOCUMENT = "CORRUPT_DOCUMENT"
    ENCRYPTED_DOCUMENT = "ENCRYPTED_DOCUMENT"
    OCR_REQUIRED = "OCR_REQUIRED"
    OCR_FAILED = "OCR_FAILED"


class ParseError(Exception):
    """Raised when a document cannot be parsed truthfully."""

    def __init__(self, code: ErrorCode | str, message: str) -> None:
        resolved = ErrorCode(code) if not isinstance(code, ErrorCode) else code
        super().__init__(f"{resolved.value}: {message}")
        self.code = resolved
        self.message = message


class ProvenanceError(ValueError):
    """Raised when a chunk cannot be verified against its source document blocks."""


__all__ = ["ErrorCode", "ParseError", "ProvenanceError"]
