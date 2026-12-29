"""MIME HTML (.mht/.mhtml) single-file web/help archive parsing (stdlib email + bs4)."""

from __future__ import annotations

import codecs
import email
import email.errors
import email.policy
import importlib.util
import re
from email.message import Message

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument
from docloc.parsers.base import (
    FILE_TOO_LARGE_MESSAGE,
    ParseOptions,
    ParserCapability,
    is_safe_web_encoding,
    missing_dependency_hint,
)
from docloc.parsers.html import decode_html, parse_html_blocks
from docloc.parsers.text import _reject_binary_text, decode_text

_INSTALL_HINT = missing_dependency_hint("beautifulsoup4")
_STRONG_MIME_HEADERS = frozenset(
    {
        "mime-version",
        "content-type",
        "snapshot-content-location",
    }
)
_COMPANION_MIME_HEADERS = frozenset({"content-transfer-encoding", "from", "subject"})
_BASE64_DEFECTS = (
    email.errors.InvalidBase64CharactersDefect,
    email.errors.InvalidBase64LengthDefect,
    email.errors.InvalidBase64PaddingDefect,
)
_BLANK_LINE_RE = re.compile(r"\n[ \t]*\n")


def _is_utf8_codec(name: str) -> bool:
    try:
        return codecs.lookup(name).name == "utf-8"
    except LookupError:
        return False


def _decode_part_bytes(
    raw: bytes,
    declared_charset: str | None,
    options: ParseOptions,
    *,
    is_html: bool,
) -> tuple[str, str]:
    if declared_charset and is_safe_web_encoding(declared_charset):
        effective = (
            "utf-8-sig"
            if raw.startswith(codecs.BOM_UTF8) and _is_utf8_codec(declared_charset)
            else declared_charset
        )
        try:
            decoded = raw.decode(effective)
        except (LookupError, UnicodeError):
            pass
        else:
            _reject_binary_text(decoded)
            return decoded, declared_charset
    if is_html:
        return decode_html(raw, options)
    return decode_text(raw, options)


def _normalize_cid(value: str | tuple[str | None, str | None, str] | None) -> str:
    if not value:
        return ""
    text = value[2] if isinstance(value, tuple) else str(value)
    cleaned = text.strip().strip("<>").strip()
    if cleaned.lower().startswith("cid:"):
        cleaned = cleaned[4:].strip().strip("<>").strip()
    return cleaned.lower()


def _normalize_location(value: str | None) -> str:
    if not value:
        return ""
    return str(value).strip()


def _has_mime_headers(msg: Message) -> bool:
    header_names = {name.lower() for name in msg.keys()}
    if header_names & _STRONG_MIME_HEADERS:
        return True
    return "content-location" in header_names and bool(header_names & _COMPANION_MIME_HEADERS)


def _select_from_container(
    container: Message,
    root_locations: tuple[str, ...],
) -> tuple[Message | None, str, int]:
    """Return ``(part, part_kind, priority)`` honoring nested ``start=`` and root locations.

    Priority ranks:
      4: matched container ``start=`` HTML part
      3: matched ``Snapshot-Content-Location`` / root ``Content-Location`` HTML part
      2: matched inner ``multipart/related`` ``start=`` HTML part
      1: first HTML part
      0: first plain-text part
    """
    if not container.is_multipart():
        ctype = container.get_content_type().lower()
        if ctype in {"text/html", "application/xhtml+xml"}:
            loc = _normalize_location(container.get("Content-Location"))
            rank = 3 if loc and loc in root_locations else 1
            return container, "html", rank
        if ctype == "text/plain":
            return container, "plain", 0
        return None, "none", -1

    start_cid = _normalize_cid(container.get_param("start"))
    payload = container.get_payload()
    if not isinstance(payload, list):
        return None, "none", -1

    best_part: Message | None = None
    best_kind = "none"
    best_rank = -1

    for child in payload:
        if not isinstance(child, Message):
            continue
        disposition = str(child.get_content_disposition() or "").lower()
        if disposition == "attachment":
            continue
        cid = _normalize_cid(child.get("Content-ID"))
        is_start_match = bool(start_cid and cid and cid == start_cid)

        if child.is_multipart():
            c_part, c_kind, c_rank = _select_from_container(child, root_locations)
            if c_part is None:
                continue
            if is_start_match and c_kind == "html":
                promoted = 4
            elif c_rank == 4:
                # Inner multipart/related start= match keeps rank 2 unless outer also matched.
                promoted = 2
            else:
                promoted = c_rank
        else:
            ctype = child.get_content_type().lower()
            if ctype in {"text/html", "application/xhtml+xml"}:
                c_part, c_kind = child, "html"
                loc = _normalize_location(child.get("Content-Location"))
                if is_start_match:
                    promoted = 4
                elif loc and loc in root_locations:
                    promoted = 3
                else:
                    promoted = 1
            elif ctype == "text/plain":
                c_part, c_kind = child, "plain"
                promoted = 4 if is_start_match else 0
            else:
                continue

        if promoted > best_rank:
            best_part = c_part
            best_kind = c_kind
            best_rank = promoted
            if best_rank == 4 and best_kind == "html":
                break

    return best_part, best_kind, best_rank


def _select_primary_part(msg: Message) -> tuple[Message | None, str]:
    """Return the primary HTML part (or fallback plain-text part) from a MIME archive."""
    root_locations = tuple(
        loc
        for loc in (
            _normalize_location(msg.get("Snapshot-Content-Location")),
            _normalize_location(msg.get("Content-Location")),
        )
        if loc
    )
    part, part_kind, _ = _select_from_container(msg, root_locations)
    return part, part_kind


class MhtmlParser:
    """Parse MHTML (.mht/.mhtml) single-file web and help archives."""

    extensions: tuple[str, ...] = ("mht", "mhtml")

    def check_capability(self, kind: str) -> ParserCapability:
        if importlib.util.find_spec("bs4") is None:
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
        kind: str = "mhtml",
        source_name: str = "",
    ) -> ParsedDocument:
        if len(data) > options.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        if importlib.util.find_spec("bs4") is None:
            raise ParseError(ErrorCode.PARSER_UNAVAILABLE, _INSTALL_HINT)

        normalized_kind = kind.lower().lstrip(".")
        try:
            msg = email.message_from_bytes(data, policy=email.policy.default)
            if not _has_mime_headers(msg):
                raise ParseError(
                    ErrorCode.CORRUPT_DOCUMENT, "file is missing MIME headers required for MHTML"
                )

            primary, part_kind = _select_primary_part(msg)
            if primary is None:
                raise ParseError(
                    ErrorCode.CORRUPT_DOCUMENT, "MHTML archive contains no HTML or text content"
                )

            subject_raw = msg.get("Subject")
            subject = " ".join(str(subject_raw).split()) if subject_raw else None
            raw_payload = primary.get_payload(decode=True)
            if any(
                isinstance(defect, _BASE64_DEFECTS) for defect in getattr(primary, "defects", ())
            ):
                raise ParseError(
                    ErrorCode.CORRUPT_DOCUMENT, "MHTML part contains invalid base64 content"
                )
            if not isinstance(raw_payload, bytes):
                raise ParseError(
                    ErrorCode.CORRUPT_DOCUMENT, "MHTML content part could not be decoded"
                )
            if len(raw_payload) > options.max_bytes * 4:
                raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

            charset = primary.get_content_charset()
        except ParseError:
            raise
        except Exception as exc:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT, "MHTML archive could not be parsed"
            ) from exc

        if part_kind == "html":
            html_text, encoding = _decode_part_bytes(raw_payload, charset, options, is_html=True)
            blocks = parse_html_blocks(
                html_text,
                block_kind=LocatorKind.HTML_BLOCK,
                table_kind=LocatorKind.HTML_TABLE,
                fallback_heading=subject,
            )
            return ParsedDocument(
                blocks=blocks,
                source_name=source_name,
                format=normalized_kind,
                diagnostics=[f"parsed MHTML HTML part (decoded as {encoding})"],
            )

        plain_text, encoding = _decode_part_bytes(raw_payload, charset, options, is_html=False)
        normalized = plain_text.replace("\r\n", "\n").replace("\r", "\n")
        blocks = []
        para_index = 0
        for chunk in _BLANK_LINE_RE.split(normalized):
            cleaned = chunk.strip()
            if cleaned:
                blocks.append(
                    ParsedBlock(
                        text=cleaned,
                        locator=Locator(
                            kind=LocatorKind.HTML_BLOCK,
                            paragraph=para_index,
                            heading=subject,
                        ),
                        heading=subject,
                    )
                )
                para_index += 1
        return ParsedDocument(
            blocks=blocks,
            source_name=source_name,
            format=normalized_kind,
            diagnostics=[f"parsed MHTML plain-text part (decoded as {encoding})"],
        )


__all__ = ["MhtmlParser"]
