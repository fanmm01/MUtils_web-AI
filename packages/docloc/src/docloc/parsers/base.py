"""Parser protocols, options, capability reporting, and shared size/dependency helpers."""

from __future__ import annotations

import codecs
import io
import re
import zipfile
import zlib
from dataclasses import dataclass
from typing import BinaryIO, Protocol, runtime_checkable

from docloc.errors import ErrorCode, ParseError
from docloc.models import ParsedBlock, ParsedDocument

_DEFAULT_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030")
_READ_CHUNK = 1024 * 1024
_ZIP_READ_CHUNK = 64 * 1024
ZIP_DECOMPRESSION_FLOOR = 1024 * 1024
ZIP_MAX_EXPANSION_RATIO = 100
ZIP_HARD_MAX_UNCOMPRESSED = 256 * 1024 * 1024
FILE_TOO_LARGE_MESSAGE = "file exceeds the configured size limit"
_XML_DTD_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)(?=[\s\[>])", re.IGNORECASE)
_PRINTER_SETTINGS_BIN_RE = re.compile(r"^(?:ppt|xl|word)/printersettings/[^/]+\.bin$")
_SAFE_APPLE_PLIST_DOCTYPE_RE = re.compile(
    rb'<!DOCTYPE\s+plist\s+PUBLIC\s+"-//Apple//DTD PLIST 1\.0//EN"\s+'
    rb'"http://www\.apple\.com/DTDs/PropertyList-1\.0\.dtd"\s*>',
    re.IGNORECASE,
)
_FORBIDDEN_WEB_ENCODINGS = frozenset(
    {
        "unicode_escape",
        "raw_unicode_escape",
        "unicode-escape",
        "raw-unicode-escape",
        "idna",
        "punycode",
        "palmos",
        "undefined",
        "oem",
        "mbcs",
        "hex",
        "hex_codec",
        "base64",
        "base64_codec",
        "bz2",
        "bz2_codec",
        "zlib",
        "zlib_codec",
        "quopri",
        "quopri_codec",
        "uu",
        "uu_codec",
        "rot_13",
        "rot13",
        "utf-7",
        "utf_7",
        "utf7",
        "hz",
        "hz-gb-2312",
    }
)


def missing_dependency_hint(packages: str | tuple[str, ...]) -> str:
    """Return a consistent, grammatical diagnostic when required parser packages are absent."""
    names = (packages,) if isinstance(packages, str) else packages
    if len(names) == 1:
        return f"{names[0]} is not installed; install docloc with its required dependencies"
    joined = ", ".join(names)
    return f"{joined} are not installed; install docloc with its required dependencies"


def read_limited(stream: BinaryIO, max_bytes: int) -> bytes:
    """Read at most ``max_bytes`` from ``stream``, failing closed if exceeded."""
    if isinstance(max_bytes, bool) or max_bytes < 1:
        raise ValueError("max_bytes must be >= 1")
    chunks: list[bytes] = []
    total = 0
    while True:
        piece = stream.read(min(_READ_CHUNK, max_bytes - total + 1))
        if piece is None:
            raise BlockingIOError("parsing requires a readable blocking stream")
        if not piece:
            return b"".join(chunks)
        total += len(piece)
        if total > max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
        chunks.append(piece)


def compute_decompression_limit(
    max_bytes: int,
    archive_size: int,
    *,
    max_ratio: int = ZIP_MAX_EXPANSION_RATIO,
    floor: int = ZIP_DECOMPRESSION_FLOOR,
) -> int:
    """Compute a bounded uncompressed byte ceiling from both configured and actual sizes."""
    if isinstance(max_bytes, bool) or max_bytes < 1:
        raise ValueError("max_bytes must be >= 1")
    ratio_cap = max(floor, max(0, archive_size) * max_ratio)
    return min(max_bytes * 8, ratio_cap, ZIP_HARD_MAX_UNCOMPRESSED)


def xml_has_dtd_or_entity(raw: bytes) -> bool:
    """Detect ``<!DOCTYPE`` or ``<!ENTITY`` declarations across ASCII/UTF-8/16/32 XML bytes."""
    candidates: list[bytes] = [raw]
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        encoding = "utf-32-le" if raw.startswith(codecs.BOM_UTF32_LE) else "utf-32-be"
        candidates.append(raw[4:].decode(encoding, errors="ignore").encode("utf-8", "ignore"))
    elif raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16-le" if raw.startswith(codecs.BOM_UTF16_LE) else "utf-16-be"
        candidates.append(raw[2:].decode(encoding, errors="ignore").encode("utf-8", "ignore"))
    elif len(raw) >= 4 and (raw[1:2] == b"\x00" or raw[0:1] == b"\x00"):
        for encoding in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
            try:
                candidates.append(raw.decode(encoding, errors="ignore").encode("utf-8", "ignore"))
            except LookupError:
                continue
    return any(_XML_DTD_RE.search(buf) is not None for buf in candidates)


class ZipBudget:
    """Cumulative streaming decompression budget that never trusts ZIP header sizes."""

    def __init__(self, max_uncompressed: int) -> None:
        if isinstance(max_uncompressed, bool) or max_uncompressed < 1:
            raise ValueError("max_uncompressed must be >= 1")
        self._limit = max_uncompressed
        self._used = 0

    @classmethod
    def for_archive(
        cls,
        max_bytes: int,
        archive_size: int,
        *,
        max_ratio: int = ZIP_MAX_EXPANSION_RATIO,
        floor: int = ZIP_DECOMPRESSION_FLOOR,
    ) -> ZipBudget:
        return cls(
            compute_decompression_limit(
                max_bytes, archive_size, max_ratio=max_ratio, floor=floor
            )
        )

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def used(self) -> int:
        return self._used

    def read(
        self,
        zf: zipfile.ZipFile,
        member: str | zipfile.ZipInfo,
        *,
        reject_xml_dtd: bool = False,
        archive_label: str = "archive",
    ) -> bytes:
        """Stream one ZIP member within the shared uncompressed budget."""
        try:
            info = member if isinstance(member, zipfile.ZipInfo) else zf.getinfo(member)
        except KeyError as exc:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT, f"{archive_label} is missing an expected entry"
            ) from exc
        if info.flag_bits & 0x1:
            raise ParseError(
                ErrorCode.ENCRYPTED_DOCUMENT, f"{archive_label} contains encrypted entries"
            )
        chunks: list[bytes] = []
        try:
            with zf.open(info, "r") as handle:
                while True:
                    piece = handle.read(_ZIP_READ_CHUNK)
                    if not piece:
                        break
                    self._used += len(piece)
                    if self._used > self._limit:
                        raise ParseError(
                            ErrorCode.FILE_TOO_LARGE,
                            f"{archive_label} exceeds the uncompressed size limit",
                        )
                    chunks.append(piece)
        except ParseError:
            raise
        except RuntimeError as exc:
            if "encrypted" in str(exc).lower() or "password" in str(exc).lower():
                raise ParseError(
                    ErrorCode.ENCRYPTED_DOCUMENT, f"{archive_label} is encrypted"
                ) from exc
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT, f"{archive_label} entry could not be read"
            ) from exc
        except (zipfile.BadZipFile, NotImplementedError, zlib.error, EOFError, OSError) as exc:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT, f"{archive_label} entry is corrupt or unsupported"
            ) from exc
        payload = b"".join(chunks)
        if reject_xml_dtd and xml_has_dtd_or_entity(payload):
            normalized = info.filename.lower().replace("\\", "/")
            sanitized = (
                _SAFE_APPLE_PLIST_DOCTYPE_RE.sub(b"", payload)
                if _PRINTER_SETTINGS_BIN_RE.match(normalized)
                else payload
            )
            if xml_has_dtd_or_entity(sanitized):
                raise ParseError(
                    ErrorCode.CORRUPT_DOCUMENT,
                    f"{archive_label} member contains forbidden DTD/ENTITY declaration",
                )
        return payload


def validate_zip_archive(
    data: bytes,
    options: ParseOptions,
    *,
    reject_xml_dtd: bool = False,
    archive_label: str = "archive",
) -> None:
    """Validate a ZIP-backed document against encryption, bombs, and optional XML DTDs."""
    budget = ZipBudget.for_archive(options.max_bytes, len(data))
    try:
        zf = zipfile.ZipFile(io.BytesIO(data), "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise ParseError(
            ErrorCode.CORRUPT_DOCUMENT, f"{archive_label} could not be opened"
        ) from exc
    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            budget.read(zf, info, reject_xml_dtd=reject_xml_dtd, archive_label=archive_label)


def is_safe_web_encoding(name: str) -> bool:
    """Return True only if ``name`` resolves to a real character encoding safe for web input."""
    cleaned = name.strip().lower()
    if not cleaned or cleaned in _FORBIDDEN_WEB_ENCODINGS:
        return False
    try:
        info = codecs.lookup(cleaned)
    except LookupError:
        return False
    canonical = info.name.lower()
    if canonical in _FORBIDDEN_WEB_ENCODINGS:
        return False
    return bool(getattr(info, "_is_text_encoding", True))


@dataclass(frozen=True, slots=True)
class ParseOptions:
    """Per-call parsing options."""

    max_bytes: int = 200 * 1024 * 1024
    encoding_fallbacks: tuple[str, ...] = _DEFAULT_ENCODINGS
    pdf_password: str | None = None
    fail_on_ocr_required: bool = True

    def __post_init__(self) -> None:
        if isinstance(self.max_bytes, bool) or self.max_bytes < 1:
            raise ValueError("max_bytes must be >= 1")


@dataclass(frozen=True, slots=True)
class ParserCapability:
    """Honest runtime availability report for one file extension."""

    kind: str
    available: bool
    diagnostic: str = ""
    extra: str | None = None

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
    """Optional extension point for recognizing image-only PDF pages."""

    def extract_pages(
        self,
        data: bytes,
        page_numbers: list[int],
        options: ParseOptions,
    ) -> list[ParsedBlock]: ...


@runtime_checkable
class FormatParser(Protocol):
    """Protocol implemented by built-in and custom document parsers."""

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


__all__ = [
    "FILE_TOO_LARGE_MESSAGE",
    "FormatParser",
    "OCRHook",
    "ParseOptions",
    "ParserCapability",
    "ZIP_DECOMPRESSION_FLOOR",
    "ZIP_HARD_MAX_UNCOMPRESSED",
    "ZIP_MAX_EXPANSION_RATIO",
    "ZipBudget",
    "compute_decompression_limit",
    "is_safe_web_encoding",
    "missing_dependency_hint",
    "read_limited",
    "validate_zip_archive",
    "xml_has_dtd_or_entity",
]
