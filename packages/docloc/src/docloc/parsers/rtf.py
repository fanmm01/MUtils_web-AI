"""Rich Text Format (.rtf) document parsing via a built-in linear byte state machine."""

from __future__ import annotations

import codecs
from dataclasses import dataclass

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument
from docloc.parsers.base import (
    FILE_TOO_LARGE_MESSAGE,
    ParseOptions,
    ParserCapability,
    is_safe_web_encoding,
)

_CODEPAGE_MAP: dict[int, str] = {
    437: "cp437",
    708: "iso8859_6",
    850: "cp850",
    852: "cp852",
    860: "cp860",
    862: "cp862",
    863: "cp863",
    865: "cp865",
    866: "cp866",
    874: "cp874",
    932: "cp932",
    936: "gb18030",
    949: "cp949",
    950: "cp950",
    1250: "cp1250",
    1251: "cp1251",
    1252: "cp1252",
    1253: "cp1253",
    1254: "cp1254",
    1255: "cp1255",
    1256: "cp1256",
    1257: "cp1257",
    1258: "cp1258",
    10000: "mac_roman",
    10001: "cp932",
    10002: "cp950",
    10003: "cp949",
    10004: "mac_arabic",
    10005: "mac_hebrew",
    10006: "mac_greek",
    10007: "mac_cyrillic",
    10008: "gb18030",
    10029: "mac_latin2",
    10081: "mac_turkish",
    20127: "ascii",
    28591: "latin-1",
    28592: "iso8859_2",
    28595: "iso8859_5",
    28597: "iso8859_7",
    28599: "iso8859_9",
    65001: "utf-8",
}

_FCHARSET_TO_CODEPAGE: dict[int, str] = {
    0: "cp1252",
    77: "mac_roman",
    128: "cp932",
    129: "cp949",
    130: "johab",
    134: "gb18030",
    136: "cp950",
    161: "cp1253",
    162: "cp1254",
    163: "cp1258",
    177: "cp1255",
    178: "cp1256",
    186: "cp1257",
    204: "cp1251",
    222: "cp874",
    238: "cp1250",
    254: "cp437",
    255: "cp850",
}

_IGNORABLE_DESTINATIONS = frozenset(
    {
        b"fonttbl",
        b"colortbl",
        b"stylesheet",
        b"pict",
        b"object",
        b"objdata",
        b"objclass",
        b"info",
        b"xmlnstbl",
        b"revtbl",
        b"rsidtbl",
        b"latentstyles",
        b"themedata",
        b"datastore",
        b"colorschememapping",
        b"listtable",
        b"listoverridetable",
        b"fldinst",
        b"filetbl",
        b"generator",
        b"pgptbl",
        b"defchp",
        b"defpap",
        b"blipuid",
        b"nonshppict",
        b"datafield",
        b"private",
        b"bkmkstart",
        b"bkmkend",
        b"xe",
        b"tc",
        b"txe",
        b"rxe",
        b"mpr",
        b"userprops",
    }
)

_NEWLINE_WORDS = frozenset({b"par", b"line", b"sect", b"page", b"row"})
_TAB_WORDS = frozenset({b"tab", b"cell"})
_SPACE_WORDS = frozenset({b"emspace", b"enspace", b"qmspace"})
_SYMBOL_WORDS: dict[bytes, str] = {
    b"emdash": "\u2014",
    b"endash": "\u2013",
    b"lquote": "\u2018",
    b"rquote": "\u2019",
    b"ldblquote": "\u201c",
    b"rdblquote": "\u201d",
    b"bullet": "\u2022",
}
_MAX_GROUP_DEPTH = 4_096
_HEX_VAL = [-1] * 256
for _d in range(10):
    _HEX_VAL[ord("0") + _d] = _d
for _d in range(6):
    _HEX_VAL[ord("a") + _d] = 10 + _d
    _HEX_VAL[ord("A") + _d] = 10 + _d


@dataclass(slots=True)
class _RtfState:
    font_cp: str | None
    uc_skip: int
    skip: bool
    star_skip: bool
    in_fonttbl: bool
    font_id: int | None
    expect_dest: bool


def _resolve_codepage(codepage_num: int) -> str | None:
    mapped = _CODEPAGE_MAP.get(codepage_num)
    if mapped is not None:
        return mapped
    if codepage_num <= 0:
        return None
    candidate = f"cp{codepage_num}"
    if is_safe_web_encoding(candidate):
        return candidate
    return None


def _get_incremental_decoder(encoding: str) -> codecs.IncrementalDecoder:
    try:
        return codecs.getincrementaldecoder(encoding)("replace")
    except LookupError:
        return codecs.getincrementaldecoder("cp1252")("replace")


def _validate_rtf_bytes(data: bytes, options: ParseOptions) -> bytes:
    if len(data) > options.max_bytes:
        raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
    stripped = data[len(codecs.BOM_UTF8) :] if data.startswith(codecs.BOM_UTF8) else data
    stripped = stripped.lstrip()
    if not stripped.startswith(b"{\\rtf"):
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "file is not a valid RTF document")
    return stripped


def _decode_rtf_bytes(data: bytes) -> str:
    """Single-pass linear O(n) RTF byte tokenizer returning extracted plain text."""
    n = len(data)
    i = 0
    doc_codepage = "cp1252"
    font_codepages: dict[int, str] = {}
    root = _RtfState(
        font_cp=None,
        uc_skip=1,
        skip=False,
        star_skip=False,
        in_fonttbl=False,
        font_id=None,
        expect_dest=False,
    )
    stack: list[_RtfState] = [root]
    out: list[str] = []
    byte_buf = bytearray()
    active_decoder: codecs.IncrementalDecoder | None = None
    active_decoder_cp: str | None = None
    u16_buf: list[str] = []
    skip_chars = 0

    def active_cp(state: _RtfState) -> str:
        return state.font_cp if state.font_cp is not None else doc_codepage

    def ensure_decoder(cp: str) -> codecs.IncrementalDecoder:
        nonlocal active_decoder, active_decoder_cp
        if active_decoder is None or active_decoder_cp != cp:
            active_decoder = _get_incremental_decoder(cp)
            active_decoder_cp = cp
        return active_decoder

    def flush_bytes(state: _RtfState) -> None:
        nonlocal active_decoder, active_decoder_cp
        if not byte_buf and active_decoder is None:
            return
        cp = active_decoder_cp if active_decoder_cp is not None else active_cp(state)
        dec = active_decoder if active_decoder is not None else _get_incremental_decoder(cp)
        decoded = dec.decode(bytes(byte_buf), final=True)
        byte_buf.clear()
        active_decoder = None
        active_decoder_cp = None
        if decoded:
            out.append(decoded)

    def append_byte(state: _RtfState, byte_val: int) -> None:
        cp = active_cp(state)
        if active_decoder is not None and active_decoder_cp != cp:
            flush_bytes(state)
        byte_buf.append(byte_val)
        if len(byte_buf) >= 4096:
            dec = ensure_decoder(cp)
            decoded = dec.decode(bytes(byte_buf), final=False)
            byte_buf.clear()
            if decoded:
                out.append(decoded)

    def flush_u16() -> None:
        if u16_buf:
            out.append(
                "".join(u16_buf).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
            )
            u16_buf.clear()

    def emit_text(state: _RtfState, text: str) -> None:
        if not state.skip:
            flush_bytes(state)
            flush_u16()
            out.append(text)

    while i < n:
        b = data[i]
        state = stack[-1]

        if b == 0x7B:  # '{'
            flush_bytes(state)
            flush_u16()
            if len(stack) - 1 >= _MAX_GROUP_DEPTH:
                raise ParseError(
                    ErrorCode.CORRUPT_DOCUMENT,
                    "RTF group nesting depth exceeds limit",
                )
            stack.append(
                _RtfState(
                    font_cp=state.font_cp,
                    uc_skip=state.uc_skip,
                    skip=state.skip,
                    star_skip=state.star_skip,
                    in_fonttbl=state.in_fonttbl,
                    font_id=None,
                    expect_dest=True,
                )
            )
            i += 1
            continue

        if b == 0x7D:  # '}'
            flush_bytes(state)
            flush_u16()
            skip_chars = 0
            if len(stack) > 1:
                stack.pop()
            i += 1
            continue

        if b == 0x5C:  # '\\'
            i += 1
            if i >= n:
                break
            nxt = data[i]

            if (0x41 <= nxt <= 0x5A) or (0x61 <= nxt <= 0x7A):
                w_start = i
                i += 1
                while i < n and ((0x41 <= data[i] <= 0x5A) or (0x61 <= data[i] <= 0x7A)):
                    i += 1
                word = data[w_start:i].lower()

                neg = False
                if i < n and data[i] == 0x2D:  # '-'
                    neg = True
                    i += 1
                p_start = i
                while i < n and 0x30 <= data[i] <= 0x39:
                    i += 1
                param: int | None
                if i > p_start:
                    if i - p_start > 18:
                        param = None
                    else:
                        try:
                            raw_num = int(data[p_start:i])
                        except ValueError:
                            param = None
                        else:
                            param = -raw_num if neg else raw_num
                else:
                    param = None

                if word == b"bin":
                    if not state.skip:
                        flush_bytes(state)
                        flush_u16()
                    if i < n and data[i] == 0x20:
                        i += 1
                    if param is not None and param > 0:
                        i = min(n, i + param)
                    continue

                if i < n and data[i] == 0x20:
                    i += 1

                was_expecting_dest = state.expect_dest
                state.expect_dest = False

                if was_expecting_dest:
                    if word == b"fonttbl":
                        state.skip = True
                        state.in_fonttbl = True
                        continue
                    if word in _IGNORABLE_DESTINATIONS:
                        state.skip = True
                        continue

                if word == b"f" and param is not None:
                    if state.in_fonttbl and not state.star_skip:
                        state.font_id = param
                    elif not state.skip:
                        flush_bytes(state)
                        state.font_cp = font_codepages.get(param)
                    continue

                if state.in_fonttbl and not state.star_skip and state.font_id is not None:
                    if word == b"fcharset" and param is not None:
                        mapped_cp = _FCHARSET_TO_CODEPAGE.get(param)
                        if mapped_cp is not None:
                            font_codepages[state.font_id] = mapped_cp
                        continue
                    if word == b"cpg" and param is not None:
                        mapped_cp = _resolve_codepage(param)
                        if mapped_cp is not None:
                            font_codepages[state.font_id] = mapped_cp
                        continue

                if state.skip:
                    continue

                if word == b"ansicpg" and param is not None:
                    mapped_cp = _resolve_codepage(param)
                    if mapped_cp is not None:
                        flush_bytes(state)
                        doc_codepage = mapped_cp
                elif word == b"ansi":
                    flush_bytes(state)
                    doc_codepage = "cp1252"
                elif word == b"mac":
                    flush_bytes(state)
                    doc_codepage = "mac_roman"
                elif word == b"pc":
                    flush_bytes(state)
                    doc_codepage = "cp437"
                elif word == b"pca":
                    flush_bytes(state)
                    doc_codepage = "cp850"
                elif word == b"uc" and param is not None and param >= 0:
                    state.uc_skip = param
                elif word == b"u" and param is not None:
                    flush_bytes(state)
                    if -32768 <= param < 0:
                        u16_buf.append(chr(param + 65536))
                    elif 0 <= param <= 0xFFFF:
                        u16_buf.append(chr(param))
                    else:
                        u16_buf.append("\ufffd")
                    skip_chars = state.uc_skip
                elif word in _NEWLINE_WORDS:
                    skip_chars = 0
                    emit_text(state, "\n")
                elif word in _TAB_WORDS:
                    skip_chars = 0
                    emit_text(state, "\t")
                elif word in _SPACE_WORDS:
                    emit_text(state, " ")
                elif word in _SYMBOL_WORDS:
                    emit_text(state, _SYMBOL_WORDS[word])
                continue

            # Control symbol
            i += 1
            if nxt == 0x2A:  # '*'
                state.skip = True
                state.star_skip = True
                state.expect_dest = True
                continue

            if nxt == 0x27:  # '\'' hex escape
                if i < n:
                    h1 = _HEX_VAL[data[i]]
                    if h1 >= 0:
                        if i + 1 < n:
                            h2 = _HEX_VAL[data[i + 1]]
                            if h2 >= 0:
                                byte_val = (h1 << 4) | h2
                                i += 2
                                if not state.skip:
                                    state.expect_dest = False
                                    if skip_chars > 0:
                                        skip_chars -= 1
                                    else:
                                        flush_u16()
                                        append_byte(state, byte_val)
                            else:
                                i += 1
                        else:
                            i += 1
                continue

            if state.skip:
                continue

            if nxt in (0x5C, 0x7B, 0x7D):  # '\\', '{', '}'
                state.expect_dest = False
                if skip_chars > 0:
                    skip_chars -= 1
                else:
                    flush_u16()
                    append_byte(state, nxt)
            elif nxt == 0x7E:  # '~' non-breaking space
                state.expect_dest = False
                if skip_chars > 0:
                    skip_chars -= 1
                else:
                    emit_text(state, " ")
            elif nxt == 0x2D:  # '-' optional hyphen
                state.expect_dest = False
                if skip_chars > 0:
                    skip_chars -= 1
            elif nxt == 0x5F:  # '_' non-breaking hyphen
                state.expect_dest = False
                if skip_chars > 0:
                    skip_chars -= 1
                else:
                    emit_text(state, "-")
            elif nxt in (0x0A, 0x0D):  # '\<newline>' == \par
                state.expect_dest = False
                skip_chars = 0
                emit_text(state, "\n")
            continue

        # Raw literal byte
        i += 1
        if b in (0x0D, 0x0A):
            continue
        if state.skip:
            continue
        if state.expect_dest and b in (0x20, 0x09):
            continue
        state.expect_dest = False

        if skip_chars > 0:
            skip_chars -= 1
            continue

        flush_u16()
        append_byte(state, b)

    top = stack[-1]
    flush_bytes(top)
    flush_u16()
    return "".join(out)


def parse_rtf_blocks(data: bytes, options: ParseOptions) -> list[ParsedBlock]:
    """Decode and parse RTF bytes into paragraph-located blocks."""
    validated = _validate_rtf_bytes(data, options)
    plain = _decode_rtf_bytes(validated).replace("\r\n", "\n").replace("\r", "\n")

    blocks: list[ParsedBlock] = []
    para_index = 0
    for line in plain.split("\n"):
        cleaned = " ".join(line.split())
        if cleaned:
            blocks.append(
                ParsedBlock(
                    text=cleaned,
                    locator=Locator(kind=LocatorKind.WORD_PARAGRAPH, paragraph=para_index),
                )
            )
            para_index += 1
    return blocks


class RtfParser:
    """Parse Rich Text Format (.rtf) documents into located paragraph blocks."""

    extensions: tuple[str, ...] = ("rtf",)

    def check_capability(self, kind: str) -> ParserCapability:
        return ParserCapability(kind=kind, available=True)

    def parse(
        self,
        data: bytes,
        options: ParseOptions,
        *,
        kind: str = "rtf",
        source_name: str = "",
    ) -> ParsedDocument:
        blocks = parse_rtf_blocks(data, options)
        return ParsedDocument(
            blocks=blocks,
            source_name=source_name,
            format="rtf",
            diagnostics=["parsed RTF document via built-in reader"],
        )


__all__ = ["RtfParser", "parse_rtf_blocks"]
