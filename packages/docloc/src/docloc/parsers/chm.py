"""Pure-Python Microsoft Compiled HTML Help (.chm / ITSF + LZX) parser."""

from __future__ import annotations

import importlib.util
import posixpath
import struct
import urllib.parse
from dataclasses import dataclass

from docloc.errors import ErrorCode, ParseError
from docloc.models import LocatorKind, ParsedBlock, ParsedDocument
from docloc.parsers.base import (
    FILE_TOO_LARGE_MESSAGE,
    ParseOptions,
    ParserCapability,
    compute_decompression_limit,
    missing_dependency_hint,
)
from docloc.parsers.html import decode_html, parse_html_blocks

_INSTALL_HINT = missing_dependency_hint("beautifulsoup4")
_ITSF_MAGIC = b"ITSF"
_ITSP_MAGIC = b"ITSP"
_PMGL_MAGIC = b"PMGL"
_LZXC_MAGIC = b"LZXC"
_LZX_FRAME_SIZE = 0x8000
_HTML_SUFFIXES = (".htm", ".html", ".xhtml")

_CONTROL_DATA_PATH = "::dataspace/storage/mscompressed/controldata"
_CONTENT_PATH = "::dataspace/storage/mscompressed/content"
_RESET_TABLE_PATH = (
    "::dataspace/storage/mscompressed/transform/"
    "{7fc28940-9d31-11d0-9b27-00a0c91e9c7c}/instancedata/resettable"
)
_TRANSFORM_LIST_PATH = "::dataspace/storage/mscompressed/transform/list"
_LZX_TRANSFORM_GUID = "{7fc28940-9d31-11d0-9b27-00a0c91e9c7c}"
# Microsoft hhc.exe historically wrote 38 bytes (19 UTF-16LE chars) instead of 76 bytes.
_MIN_LZX_GUID_PREFIX = 19

_LCID_ENCODINGS: dict[int, str] = {
    0x0401: "cp1256",  # Arabic
    0x0402: "cp1251",  # Bulgarian
    0x0404: "cp950",  # Chinese (Traditional)
    0x0C04: "cp950",  # Chinese (Hong Kong)
    0x0405: "cp1250",  # Czech
    0x0406: "cp1252",  # Danish
    0x0407: "cp1252",  # German
    0x0408: "cp1253",  # Greek
    0x0409: "cp1252",  # English (US)
    0x0809: "cp1252",  # English (UK)
    0x0C09: "cp1252",  # English (AU)
    0x1009: "cp1252",  # English (CA)
    0x040A: "cp1252",  # Spanish (Traditional)
    0x0C0A: "cp1252",  # Spanish (Modern)
    0x040B: "cp1252",  # Finnish
    0x040C: "cp1252",  # French
    0x040D: "cp1255",  # Hebrew
    0x040E: "cp1250",  # Hungarian
    0x0410: "cp1252",  # Italian
    0x0411: "cp932",  # Japanese
    0x0412: "cp949",  # Korean
    0x0413: "cp1252",  # Dutch
    0x0414: "cp1252",  # Norwegian
    0x0415: "cp1250",  # Polish
    0x0416: "cp1252",  # Portuguese (BR)
    0x0816: "cp1252",  # Portuguese (PT)
    0x0418: "cp1250",  # Romanian
    0x0419: "cp1251",  # Russian
    0x041B: "cp1250",  # Slovak
    0x041D: "cp1252",  # Swedish
    0x041E: "cp874",  # Thai
    0x041F: "cp1254",  # Turkish
    0x0422: "cp1251",  # Ukrainian
    0x042A: "cp1258",  # Vietnamese
    0x0804: "gb18030",  # Chinese (Simplified)
    0x1004: "gb18030",  # Chinese (Singapore)
}

# MS-LZX position slot counts by window bit size (15..21)
_NUM_POSITION_SLOTS: dict[int, int] = {
    15: 30,
    16: 32,
    17: 34,
    18: 36,
    19: 38,
    20: 42,
    21: 50,
}
_EXTRA_BITS: tuple[int, ...] = tuple(
    0 if slot < 4 else (17 if slot >= 36 else (slot // 2) - 1) for slot in range(51)
)


def _build_position_base() -> tuple[int, ...]:
    bases: list[int] = []
    acc = 0
    for eb in _EXTRA_BITS:
        bases.append(acc)
        acc += 1 << eb
    return tuple(bases)


_POSITION_BASE: tuple[int, ...] = _build_position_base()


@dataclass(frozen=True, slots=True)
class _DirEntry:
    path: str
    section: int
    offset: int
    length: int


def _read_encint(buf: bytes, pos: int, limit: int) -> tuple[int, int]:
    """Read an MS-ITSF ENCINT (7-bit big-endian varint)."""
    value = 0
    for _ in range(10):
        if pos >= limit:
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "truncated ENCINT in CHM directory")
        byte = buf[pos]
        pos += 1
        value = (value << 7) | (byte & 0x7F)
        if not (byte & 0x80):
            return value, pos
    raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "overlong ENCINT in CHM directory")


def _with_lcid_encoding(options: ParseOptions, lcid_encoding: str | None) -> ParseOptions:
    if not lcid_encoding:
        return options
    utf8_prefix: list[str] = []
    rest: list[str] = []
    seen: set[str] = set()
    for enc in options.encoding_fallbacks:
        low = enc.strip().lower()
        if not low or low in seen:
            continue
        seen.add(low)
        if low in ("utf-8-sig", "utf-8"):
            utf8_prefix.append(enc)
        else:
            rest.append(enc)
    lcid_low = lcid_encoding.lower()
    merged = (*utf8_prefix, lcid_encoding, *(enc for enc in rest if enc.lower() != lcid_low))
    return ParseOptions(
        max_bytes=options.max_bytes,
        encoding_fallbacks=merged,
        pdf_password=options.pdf_password,
        fail_on_ocr_required=options.fail_on_ocr_required,
    )


def _looks_like_gb18030_cjk(raw: bytes) -> bool:
    """Return True when bytes decode cleanly as GB18030 with strong CJK two-byte density."""
    if not any(b >= 0x80 for b in raw):
        return False
    try:
        raw.decode("gb18030")
    except UnicodeDecodeError:
        return False
    n = len(raw)
    i = 0
    non_ascii = 0
    cjk_pairs = 0
    while i < n:
        b0 = raw[i]
        if b0 < 0x80:
            i += 1
            continue
        if i + 1 < n:
            b1 = raw[i + 1]
            if (
                0x30 <= b1 <= 0x39
                and i + 3 < n
                and raw[i + 2] >= 0x81
                and 0x30 <= raw[i + 3] <= 0x39
            ):
                non_ascii += 2
                i += 4
                continue
            if 0x81 <= b0 <= 0xFE and 0xA1 <= b1 <= 0xFE:
                cjk_pairs += 1
                non_ascii += 2
                i += 2
                continue
            non_ascii += 1 + (1 if b1 >= 0x80 else 0)
            i += 2
            continue
        non_ascii += 1
        i += 1
    return cjk_pairs >= 2 and (cjk_pairs * 2) >= non_ascii * 0.3


def _promote_gb18030_over_cp1252(raw: bytes, fallbacks: tuple[str, ...]) -> tuple[str, ...]:
    lowered = [enc.strip().lower() for enc in fallbacks]
    if "cp1252" not in lowered or "gb18030" not in lowered:
        return fallbacks
    cp_idx = lowered.index("cp1252")
    gb_idx = lowered.index("gb18030")
    if gb_idx < cp_idx:
        return fallbacks
    try:
        raw.decode("utf-8")
        return fallbacks
    except UnicodeDecodeError:
        pass
    if not _looks_like_gb18030_cjk(raw):
        return fallbacks
    reordered = list(fallbacks)
    gb_entry = reordered.pop(gb_idx)
    reordered.insert(cp_idx, gb_entry)
    return tuple(reordered)


def _promote_options_gb18030(raw: bytes, options: ParseOptions) -> ParseOptions:
    reordered = _promote_gb18030_over_cp1252(raw, options.encoding_fallbacks)
    if reordered == options.encoding_fallbacks:
        return options
    return ParseOptions(
        max_bytes=options.max_bytes,
        encoding_fallbacks=reordered,
        pdf_password=options.pdf_password,
        fail_on_ocr_required=options.fail_on_ocr_required,
    )


def _decode_pmgl_name(raw_name: bytes, fallbacks: tuple[str, ...]) -> str:
    try:
        return raw_name.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for enc in _promote_gb18030_over_cp1252(raw_name, fallbacks):
        if enc.strip().lower() in ("utf-8", "utf-8-sig"):
            continue
        try:
            return raw_name.decode(enc)
        except (LookupError, TypeError, UnicodeError):
            continue
    return raw_name.decode("utf-8", errors="replace")


def _parse_itsf_directory(
    data: bytes,
    options: ParseOptions | None = None,
) -> tuple[int, dict[str, _DirEntry], str | None]:
    """Parse ITSF header + ITSP/PMGL directory entries and detect header LCID encoding."""
    if len(data) < 88 or data[:4] != _ITSF_MAGIC:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "file is not a valid CHM (ITSF) document")

    version, header_len = struct.unpack_from("<II", data, 4)
    if version not in (2, 3) or header_len < 88 or header_len > len(data):
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "unsupported or invalid ITSF header")

    _sec0_off, _sec0_len, dir_off, dir_len = struct.unpack_from("<QQQQ", data, 56)
    if version >= 3:
        if header_len < 96 or len(data) < 96:
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "truncated or invalid ITSF v3 header")
        (content_offset,) = struct.unpack_from("<Q", data, 88)
    else:
        content_offset = dir_off + dir_len

    if dir_off + 84 > len(data) or dir_off + dir_len > len(data):
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "CHM directory bounds exceed file size")
    if data[dir_off : dir_off + 4] != _ITSP_MAGIC:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "CHM directory is missing ITSP header")

    itsp_ver, itsp_hdr_len, _unk, chunk_size = struct.unpack_from("<IIII", data, dir_off + 4)
    if itsp_ver != 1 or itsp_hdr_len < 52 or chunk_size < 64:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "invalid CHM ITSP directory header")
    (num_chunks,) = struct.unpack_from("<I", data, dir_off + 44)

    (lcid,) = struct.unpack_from("<I", data, 20)
    if (lcid not in _LCID_ENCODINGS or lcid == 0x0409) and dir_off + 52 <= len(data):
        (itsp_lcid,) = struct.unpack_from("<I", data, dir_off + 48)
        if itsp_lcid in _LCID_ENCODINGS and (
            lcid not in _LCID_ENCODINGS or _LCID_ENCODINGS[itsp_lcid] != "cp1252"
        ):
            lcid = itsp_lcid
    lcid_encoding = _LCID_ENCODINGS.get(lcid)
    effective_opts = options if options is not None else ParseOptions()
    name_fallbacks = _with_lcid_encoding(effective_opts, lcid_encoding).encoding_fallbacks

    chunks_start = dir_off + itsp_hdr_len
    dir_end = dir_off + dir_len
    entries: dict[str, _DirEntry] = {}

    for chunk_idx in range(num_chunks):
        cstart = chunks_start + chunk_idx * chunk_size
        cend = cstart + chunk_size
        if cend > dir_end or cend > len(data):
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "CHM directory chunk exceeds file bounds")
        sig = data[cstart : cstart + 4]
        if sig != _PMGL_MAGIC:
            continue
        (free_space,) = struct.unpack_from("<I", data, cstart + 4)
        if free_space > chunk_size - 20:
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "invalid PMGL free_space in CHM")
        pos = cstart + 20
        limit = cend - free_space
        while pos < limit:
            name_len, pos = _read_encint(data, pos, limit)
            if pos + name_len > limit:
                raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "truncated entry name in CHM PMGL")
            raw_name = data[pos : pos + name_len]
            pos += name_len
            section, pos = _read_encint(data, pos, limit)
            offset, pos = _read_encint(data, pos, limit)
            length, pos = _read_encint(data, pos, limit)
            name = _decode_pmgl_name(raw_name, name_fallbacks)
            entries[name.lower()] = _DirEntry(
                path=name, section=section, offset=offset, length=length
            )

    return content_offset, entries, lcid_encoding


def _read_section0(data: bytes, content_offset: int, entry: _DirEntry) -> bytes:
    start = content_offset + entry.offset
    end = start + entry.length
    if start < 0 or end > len(data):
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, f"CHM section-0 entry {entry.path!r} OOB")
    return data[start:end]


class _LzxBitReader:
    """16-bit little-endian MSB-first bitstream reader for MS-LZX."""

    def __init__(self, data: bytes, pos: int = 0) -> None:
        self._data = data
        self._len = len(data)
        self._pos = pos
        self._buf = 0
        self._bits = 0
        self._eof_bits = 0
        self._odd_tail = False

    def has_buffered_bits(self) -> bool:
        return self._bits > self._eof_bits

    def seek(self, byte_pos: int) -> None:
        if byte_pos < 0 or byte_pos > self._len:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT, "CHM LZX reset offset is out of bounds"
            )
        self._pos = byte_pos
        self._buf = 0
        self._bits = 0
        self._eof_bits = 0
        self._odd_tail = False

    def ensure(self, n: int) -> None:
        data = self._data
        total = self._len
        pos = self._pos
        buf = self._buf
        bits = self._bits
        eof_bits = self._eof_bits
        odd_tail = self._odd_tail
        while bits < n:
            if pos + 1 < total:
                word = data[pos] | (data[pos + 1] << 8)
                pos += 2
            elif pos < total:
                word = data[pos]
                pos += 1
                odd_tail = True
            else:
                word = 0
                eof_bits += 16
            buf = (buf << 16) | word
            bits += 16
        self._pos = pos
        self._buf = buf
        self._bits = bits
        self._eof_bits = eof_bits
        self._odd_tail = odd_tail

    def peek(self, n: int) -> int:
        if n == 0:
            return 0
        if self._bits < n:
            self.ensure(n)
        return (self._buf >> (self._bits - n)) & ((1 << n) - 1)

    def skip(self, n: int) -> None:
        if n == 0:
            return
        if self._bits < n:
            self.ensure(n)
        if self._bits - n < self._eof_bits:
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "unexpected end of CHM LZX stream")
        self._bits -= n
        self._buf &= (1 << self._bits) - 1
        if self._bits <= self._eof_bits:
            self._odd_tail = False

    def read(self, n: int) -> int:
        if n == 0:
            return 0
        if self._bits < n:
            self.ensure(n)
        if self._bits - n < self._eof_bits:
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "unexpected end of CHM LZX stream")
        bits = self._bits - n
        val = (self._buf >> bits) & ((1 << n) - 1)
        self._bits = bits
        self._buf &= (1 << bits) - 1
        if bits <= self._eof_bits:
            self._odd_tail = False
        return val

    def align_to_word(self) -> None:
        """Align to 16-bit boundary, consuming remaining bits in the current word."""
        rem = self._bits & 15
        if rem:
            self.skip(rem)

    def read_aligned_bytes(self, count: int) -> bytes:
        """Read raw bytes directly after aligning to 16-bit word boundary."""
        if count < 0:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT, "invalid uncompressed LZX block length in CHM"
            )
        self.align_to_word()
        real_bits = self._bits - self._eof_bits
        if real_bits > 0:
            real_words = real_bits // 16
            rewind_bytes = real_words * 2 - (1 if self._odd_tail else 0)
            if rewind_bytes < 0 or rewind_bytes > self._pos:
                raise ParseError(
                    ErrorCode.CORRUPT_DOCUMENT, "invalid LZX bitstream rewind position in CHM"
                )
            self._pos -= rewind_bytes
        self._buf = 0
        self._bits = 0
        self._eof_bits = 0
        self._odd_tail = False
        end = self._pos + count
        if end > self._len:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT, "truncated uncompressed LZX block in CHM"
            )
        out = self._data[self._pos : end]
        self._pos = end
        return out


class _HuffmanTable:
    """Canonical Huffman decoder with O(1) flat fast-table lookup for MS-LZX."""

    def __init__(self, lengths: list[int], max_bits: int = 16, fast_bits: int = 11) -> None:
        self._empty = True
        self._max_used = 0
        self._min_bits = max_bits
        self._fast_bits = 0
        self._fast_table: list[int] = []
        self._slow_table: dict[tuple[int, int], int] = {}

        counts = [0] * (max_bits + 1)
        for length in lengths:
            if length < 0 or length > max_bits:
                raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "invalid Huffman code length in LZX")
            if length > 0:
                counts[length] += 1

        if sum(counts) == 0:
            return

        self._empty = False
        code = 0
        next_code = [0] * (max_bits + 1)
        for bits in range(1, max_bits + 1):
            code = (code + counts[bits - 1]) << 1
            next_code[bits] = code
            if counts[bits]:
                if bits < self._min_bits:
                    self._min_bits = bits
                if bits > self._max_used:
                    self._max_used = bits

        if (code + counts[max_bits]) > (1 << max_bits):
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "oversubscribed Huffman table in LZX")

        fb = min(fast_bits, self._max_used)
        self._fast_bits = fb
        fast_table = [-1] * (1 << fb)
        slow_table: dict[tuple[int, int], int] = {}

        for sym, length in enumerate(lengths):
            if length == 0:
                continue
            sym_code = next_code[length]
            next_code[length] = sym_code + 1
            if length <= fb:
                packed = (sym << 5) | length
                shift = fb - length
                base = sym_code << shift
                fill_end = base + (1 << shift)
                for idx in range(base, fill_end):
                    fast_table[idx] = packed
            else:
                slow_table[(length, sym_code)] = sym

        self._fast_table = fast_table
        self._slow_table = slow_table

    def decode(self, reader: _LzxBitReader) -> int:
        if self._empty:
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "empty Huffman table encountered in LZX")
        fb = self._fast_bits
        entry = self._fast_table[reader.peek(fb)]
        if entry >= 0:
            reader.skip(entry & 31)
            return entry >> 5
        for bits in range(fb + 1, self._max_used + 1):
            sym = self._slow_table.get((bits, reader.peek(bits)))
            if sym is not None:
                reader.skip(bits)
                return sym
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "invalid Huffman symbol in CHM LZX stream")


def _intel_e8_decode(frame: bytearray, frame_pos: int, filesize: int) -> None:
    """Undo MS-LZX Intel E8 call-address translation on one 32 KiB frame."""
    limit = len(frame) - 10
    if limit <= 0 or filesize <= 0:
        return
    idx = 0
    while idx < limit:
        if frame[idx] == 0xE8:
            (abs_off,) = struct.unpack_from("<i", frame, idx + 1)
            cur_pos = frame_pos + idx
            if -cur_pos <= abs_off < filesize:
                rel_off = (abs_off - cur_pos) if abs_off >= 0 else (abs_off + filesize)
                if -0x80000000 <= rel_off <= 0x7FFFFFFF:
                    struct.pack_into("<i", frame, idx + 1, rel_off)
            idx += 5
        else:
            idx += 1


class _LzxDecompressor:
    """Pure-Python MS-CHM LZX stream decompressor."""

    def __init__(
        self,
        compressed: bytes,
        *,
        window_bits: int,
        reset_interval: int,
        reset_stride: int = _LZX_FRAME_SIZE,
        reset_offsets: list[int] | None = None,
    ) -> None:
        if window_bits not in _NUM_POSITION_SLOTS:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT, f"unsupported LZX window size bits={window_bits}"
            )
        self._reader = _LzxBitReader(compressed)
        self._window_size = 1 << window_bits
        self._window_mask = self._window_size - 1
        self._num_pos_slots = _NUM_POSITION_SLOTS[window_bits]
        self._main_elements = 256 + self._num_pos_slots * 8
        self._frames_per_reset = (
            max(1, reset_interval // _LZX_FRAME_SIZE) if reset_interval else 0
        )
        self._reset_stride = reset_stride
        self._reset_offsets = reset_offsets

        self._window = bytearray(self._window_size)
        self._win_pos = 0
        self._r0 = 1
        self._r1 = 1
        self._r2 = 1
        self._header_read = False
        self._intel_filesize = 0
        self._intel_started = False
        self._block_type = 0
        self._block_length = 0
        self._block_remaining = 0
        self._main_lens = [0] * self._main_elements
        self._len_lens = [0] * 249
        self._main_tree: _HuffmanTable | None = None
        self._len_tree: _HuffmanTable | None = None
        self._aligned_tree: _HuffmanTable | None = None

    def _reset_state(self) -> None:
        self._r0 = 1
        self._r1 = 1
        self._r2 = 1
        self._header_read = False
        self._intel_filesize = 0
        self._intel_started = False
        self._block_type = 0
        self._block_length = 0
        self._block_remaining = 0
        self._main_lens = [0] * self._main_elements
        self._len_lens = [0] * 249
        self._main_tree = None
        self._len_tree = None
        self._aligned_tree = None

    def _read_lengths(self, lens: list[int], first: int, last: int) -> None:
        pre_lens = [self._reader.read(4) for _ in range(20)]
        pre_tree = _HuffmanTable(pre_lens, max_bits=16, fast_bits=8)
        pos = first
        while pos < last:
            z = pre_tree.decode(self._reader)
            if z == 17:
                run = self._reader.read(4) + 4
                end = min(last, pos + run)
                lens[pos:end] = [0] * (end - pos)
                pos = end
            elif z == 18:
                run = self._reader.read(5) + 20
                end = min(last, pos + run)
                lens[pos:end] = [0] * (end - pos)
                pos = end
            elif z == 19:
                run = self._reader.read(1) + 4
                z2 = pre_tree.decode(self._reader)
                if not (0 <= z2 <= 16):
                    raise ParseError(
                        ErrorCode.CORRUPT_DOCUMENT, "invalid pretree repeat code in LZX"
                    )
                val = (lens[pos] - z2) % 17
                end = min(last, pos + run)
                lens[pos:end] = [val] * (end - pos)
                pos = end
            elif 0 <= z <= 16:
                lens[pos] = (lens[pos] - z) % 17
                pos += 1
            else:
                raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "invalid pretree code in LZX")

    def _start_block(self) -> None:
        self._block_type = self._reader.read(3)
        self._block_length = self._reader.read(24)
        self._block_remaining = self._block_length
        if self._block_type == 1:  # Verbatim
            self._read_lengths(self._main_lens, 0, 256)
            self._read_lengths(self._main_lens, 256, self._main_elements)
            self._main_tree = _HuffmanTable(self._main_lens)
            if self._main_lens[0xE8] != 0:
                self._intel_started = True
            self._read_lengths(self._len_lens, 0, 249)
            self._len_tree = _HuffmanTable(self._len_lens)
            self._aligned_tree = None
        elif self._block_type == 2:  # Aligned offset
            aligned_lens = [self._reader.read(3) for _ in range(8)]
            self._aligned_tree = _HuffmanTable(aligned_lens, max_bits=8, fast_bits=8)
            self._read_lengths(self._main_lens, 0, 256)
            self._read_lengths(self._main_lens, 256, self._main_elements)
            self._main_tree = _HuffmanTable(self._main_lens)
            if self._main_lens[0xE8] != 0:
                self._intel_started = True
            self._read_lengths(self._len_lens, 0, 249)
            self._len_tree = _HuffmanTable(self._len_lens)
        elif self._block_type == 3:  # Uncompressed
            self._intel_started = True
            if not self._reader.has_buffered_bits():
                self._reader.ensure(16)
                self._reader.skip(16)
            r_bytes = self._reader.read_aligned_bytes(12)
            self._r0, self._r1, self._r2 = struct.unpack("<III", r_bytes)
            if self._r0 == 0 or self._r1 == 0 or self._r2 == 0:
                raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "invalid R0/R1/R2 in LZX block")
        else:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT, f"invalid LZX block type {self._block_type}"
            )

    def _decompress_uncompressed_run(self, frame_out: bytearray, this_run: int) -> None:
        raw = self._reader.read_aligned_bytes(this_run)
        frame_out.extend(raw)
        win = self._window
        win_size = self._window_size
        win_pos = self._win_pos
        first_chunk = min(this_run, win_size - win_pos)
        win[win_pos : win_pos + first_chunk] = raw[:first_chunk]
        if first_chunk < this_run:
            rem = this_run - first_chunk
            win[:rem] = raw[first_chunk:]
            self._win_pos = rem
        else:
            self._win_pos = (win_pos + first_chunk) & self._window_mask
        self._block_remaining -= this_run
        if self._block_remaining == 0 and (self._block_length & 1):
            self._reader.read_aligned_bytes(1)

    def _decompress_huffman_run(self, frame_out: bytearray, this_run: int) -> None:
        main_tree = self._main_tree
        len_tree = self._len_tree
        aligned_tree = self._aligned_tree
        if main_tree is None or len_tree is None:
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "LZX Huffman trees not initialized")
        if self._block_type == 2 and aligned_tree is None:
            raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "LZX aligned tree not initialized")

        reader = self._reader
        win = self._window
        win_size = self._window_size
        win_mask = self._window_mask
        win_pos = self._win_pos
        num_pos_slots = self._num_pos_slots
        block_type = self._block_type
        block_remaining = self._block_remaining
        r0, r1, r2 = self._r0, self._r1, self._r2
        extra_bits_tbl = _EXTRA_BITS
        pos_base_tbl = _POSITION_BASE

        decode_main = main_tree.decode
        decode_len = len_tree.decode
        produced = 0

        while produced < this_run:
            sym = decode_main(reader)
            if sym < 256:
                frame_out.append(sym)
                win[win_pos] = sym
                win_pos = (win_pos + 1) & win_mask
                produced += 1
                continue

            main_el = sym - 256
            match_len = main_el & 7
            if match_len == 7:
                match_len += decode_len(reader)
            match_len += 2

            if produced + match_len > block_remaining:
                raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "LZX match exceeds block length")

            pos_slot = main_el >> 3
            if pos_slot >= num_pos_slots:
                raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "LZX position slot out of range")

            eb = extra_bits_tbl[pos_slot]
            if block_type == 2 and eb >= 3 and aligned_tree is not None:
                verbatim = reader.read(eb - 3) << 3
                formatted = pos_base_tbl[pos_slot] + verbatim + aligned_tree.decode(reader)
            else:
                formatted = pos_base_tbl[pos_slot] + reader.read(eb)

            if formatted == 0:
                match_offset = r0
            elif formatted == 1:
                match_offset = r1
                r1 = r0
                r0 = match_offset
            elif formatted == 2:
                match_offset = r2
                r2 = r0
                r0 = match_offset
            else:
                match_offset = formatted - 2
                r2 = r1
                r1 = r0
                r0 = match_offset

            if match_offset <= 0 or match_offset > win_size:
                raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "LZX match offset out of window")

            src_pos = (win_pos - match_offset) & win_mask
            if (
                match_offset >= match_len
                and src_pos + match_len <= win_size
                and win_pos + match_len <= win_size
            ):
                piece = win[src_pos : src_pos + match_len]
                frame_out.extend(piece)
                win[win_pos : win_pos + match_len] = piece
                win_pos = (win_pos + match_len) & win_mask
            else:
                for _ in range(match_len):
                    byte = win[src_pos]
                    src_pos = (src_pos + 1) & win_mask
                    frame_out.append(byte)
                    win[win_pos] = byte
                    win_pos = (win_pos + 1) & win_mask
            produced += match_len

        self._win_pos = win_pos
        self._r0, self._r1, self._r2 = r0, r1, r2
        self._block_remaining = block_remaining - produced

    def decompress(self, target_bytes: int) -> bytes:
        output = bytearray()
        frame_num = 0

        while len(output) < target_bytes:
            if (
                frame_num > 0
                and self._frames_per_reset > 0
                and frame_num % self._frames_per_reset == 0
            ):
                self._reset_state()
                byte_pos = frame_num * _LZX_FRAME_SIZE
                if (
                    self._reset_offsets is not None
                    and self._reset_stride > 0
                    and byte_pos % self._reset_stride == 0
                ):
                    rt_index = byte_pos // self._reset_stride
                    if rt_index < len(self._reset_offsets):
                        self._reader.seek(self._reset_offsets[rt_index])
                    else:
                        self._reader.align_to_word()
                else:
                    self._reader.align_to_word()

            if not self._header_read:
                e8_flag = self._reader.read(1)
                if e8_flag:
                    raw_val = (self._reader.read(16) << 16) | self._reader.read(16)
                    if raw_val >= 0x80000000:
                        raw_val -= 0x100000000
                    self._intel_filesize = raw_val
                else:
                    self._intel_filesize = 0
                self._header_read = True

            frame_todo = min(_LZX_FRAME_SIZE, target_bytes - len(output))
            frame_out = bytearray()

            while len(frame_out) < frame_todo:
                if self._block_remaining == 0:
                    self._start_block()
                this_run = min(self._block_remaining, frame_todo - len(frame_out))
                if self._block_type == 3:
                    self._decompress_uncompressed_run(frame_out, this_run)
                else:
                    self._decompress_huffman_run(frame_out, this_run)

            if len(frame_out) > frame_todo and frame_todo == _LZX_FRAME_SIZE:
                raise ParseError(
                    ErrorCode.CORRUPT_DOCUMENT, "LZX frame exceeded 32 KiB boundary"
                )

            # MS-LZX aligns the bitstream to a 16-bit word boundary at the end of every frame.
            self._reader.align_to_word()

            if (
                self._intel_started
                and self._intel_filesize > 0
                and frame_num < 32768
                and len(frame_out) > 10
            ):
                _intel_e8_decode(frame_out, frame_num * _LZX_FRAME_SIZE, self._intel_filesize)

            output.extend(frame_out[:frame_todo])
            frame_num += 1

        return bytes(output[:target_bytes])


def _is_lzx_transform_list(raw_list: bytes) -> bool:
    decoded = raw_list.decode("utf-16-le", errors="ignore").strip().strip("\x00").lower()
    if not decoded:
        return True
    if _LZX_TRANSFORM_GUID in decoded:
        return True
    return len(decoded) >= _MIN_LZX_GUID_PREFIX and _LZX_TRANSFORM_GUID.startswith(decoded)


def _decompress_section1(
    data: bytes,
    content_offset: int,
    entries: dict[str, _DirEntry],
    needed_end: int,
    max_uncompressed: int,
) -> bytes:
    if needed_end <= 0:
        return b""
    if needed_end > max_uncompressed:
        raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

    transform_entry = entries.get(_TRANSFORM_LIST_PATH)
    if transform_entry is not None:
        raw_list = _read_section0(data, content_offset, transform_entry)
        if not _is_lzx_transform_list(raw_list):
            raise ParseError(
                ErrorCode.UNSUPPORTED_FORMAT,
                "CHM uses an unsupported compression transform",
            )

    ctrl_entry = entries.get(_CONTROL_DATA_PATH)
    content_entry = entries.get(_CONTENT_PATH)
    if ctrl_entry is None or content_entry is None:
        raise ParseError(
            ErrorCode.CORRUPT_DOCUMENT,
            "CHM is missing MSCompressed ControlData or Content stream",
        )

    ctrl = _read_section0(data, content_offset, ctrl_entry)
    if len(ctrl) < 24 or ctrl[4:8] != _LZXC_MAGIC:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "invalid LZXC ControlData in CHM")

    lzxc_ver, reset_interval, window_size = struct.unpack_from("<III", ctrl, 8)
    if lzxc_ver == 2:
        reset_interval *= _LZX_FRAME_SIZE
        window_size *= _LZX_FRAME_SIZE
    elif lzxc_ver != 1:
        raise ParseError(
            ErrorCode.UNSUPPORTED_FORMAT, f"unsupported LZXC version {lzxc_ver} in CHM"
        )

    if window_size <= 0 or (window_size & (window_size - 1)) != 0:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "invalid LZXC window_size in CHM")
    if reset_interval <= 0:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "invalid LZXC reset_interval in CHM")
    window_bits = window_size.bit_length() - 1

    compressed = _read_section0(data, content_offset, content_entry)
    reset_stride = _LZX_FRAME_SIZE
    reset_offsets: list[int] | None = None
    uncompressed_len = needed_end
    rt_entry = entries.get(_RESET_TABLE_PATH)
    if rt_entry is not None:
        rt = _read_section0(data, content_offset, rt_entry)
        if len(rt) >= 40:
            _rt_ver, entry_count, entry_size, table_off = struct.unpack_from("<IIII", rt, 0)
            rt_uncomp, _rt_comp, rt_block_len = struct.unpack_from("<QQQ", rt, 16)
            if rt_uncomp > 0:
                uncompressed_len = min(needed_end, int(rt_uncomp))
            if (
                rt_block_len >= _LZX_FRAME_SIZE
                and rt_block_len % _LZX_FRAME_SIZE == 0
                and entry_size == 8
                and table_off >= 40
                and table_off + entry_count * 8 <= len(rt)
            ):
                reset_stride = int(rt_block_len)
                reset_offsets = [
                    struct.unpack_from("<Q", rt, table_off + i * 8)[0]
                    for i in range(entry_count)
                ]
                prev_off = -1
                for off in reset_offsets:
                    if off < 0 or off >= len(compressed) or off <= prev_off:
                        raise ParseError(
                            ErrorCode.CORRUPT_DOCUMENT,
                            "invalid LZX ResetTable offset in CHM",
                        )
                    prev_off = off

    decoder = _LzxDecompressor(
        compressed,
        window_bits=window_bits,
        reset_interval=reset_interval,
        reset_stride=reset_stride,
        reset_offsets=reset_offsets,
    )
    return decoder.decompress(uncompressed_len)


def _normalize_chm_path(raw: str, base_dir: str = "") -> str:
    clean = (
        urllib.parse.unquote(raw.split("#", 1)[0].split("?", 1)[0])
        .replace("\\", "/")
        .strip()
    )
    if not clean:
        return ""
    if base_dir and not clean.startswith("/"):
        clean = posixpath.join(base_dir.replace("\\", "/"), clean)
    norm = posixpath.normpath(clean).lstrip("/")
    return "" if norm in ("", ".") else "/" + norm.lower()


def _parse_hhc_topics(
    hhc_bytes: bytes,
    options: ParseOptions,
    *,
    base_dir: str = "",
) -> list[tuple[str, str]]:
    """Extract ordered (normalized_path, title) entries from a CHM .hhc TOC file."""
    from bs4 import BeautifulSoup, Tag

    html_text, _ = decode_html(hhc_bytes, _promote_options_gb18030(hhc_bytes, options))
    soup = BeautifulSoup(html_text, "html.parser")
    topics: list[tuple[str, str]] = []
    seen: set[str] = set()
    for obj in soup.find_all("object"):
        if not isinstance(obj, Tag):
            continue
        otype = str(obj.get("type") or "").lower()
        if otype and "sitemap" not in otype:
            continue
        name_val = ""
        local_val = ""
        stack = list(reversed(list(obj.children)))
        while stack:
            node = stack.pop()
            if not isinstance(node, Tag):
                continue
            tname = (node.name or "").lower()
            if tname in ("object", "li", "ul"):
                continue
            if tname == "param":
                pname = str(node.get("name") or "").strip().lower()
                pval = str(node.get("value") or "").strip()
                if pname == "name" and pval and not name_val:
                    name_val = " ".join(pval.split())
                elif pname == "local" and pval and not local_val:
                    local_val = pval
            stack.extend(reversed(list(node.children)))
        if local_val:
            norm = _normalize_chm_path(local_val, base_dir=base_dir)
            if norm and norm not in seen:
                seen.add(norm)
                topics.append((norm, name_val))
    return topics


def _is_content_html(entry: _DirEntry) -> bool:
    low = entry.path.lower()
    if low.startswith(("::", "/$", "/#")):
        return False
    return low.endswith(_HTML_SUFFIXES)


class ChmParser:
    """Parse Microsoft Compiled HTML Help (.chm) files in pure Python."""

    extensions: tuple[str, ...] = ("chm",)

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
        kind: str = "chm",
        source_name: str = "",
    ) -> ParsedDocument:
        if len(data) > options.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        if importlib.util.find_spec("bs4") is None:
            raise ParseError(ErrorCode.PARSER_UNAVAILABLE, _INSTALL_HINT)

        content_offset, entries, lcid_encoding = _parse_itsf_directory(data, options)
        html_options = _with_lcid_encoding(options, lcid_encoding)
        html_entries = {
            _normalize_chm_path(entry.path): entry
            for entry in entries.values()
            if _is_content_html(entry)
        }
        hhc_entries = [
            entry
            for entry in entries.values()
            if entry.path.lower().endswith(".hhc") and not entry.path.startswith("::")
        ]

        needed_sec1_end = 0
        for entry in (*html_entries.values(), *hhc_entries):
            if entry.section == 1:
                needed_sec1_end = max(needed_sec1_end, entry.offset + entry.length)

        max_uncompressed = compute_decompression_limit(options.max_bytes, len(data))
        sec1_data = (
            _decompress_section1(data, content_offset, entries, needed_sec1_end, max_uncompressed)
            if needed_sec1_end > 0
            else b""
        )

        # Fail fast on .hhc TOC entries before BeautifulSoup parsing; invalid/out-of-bounds
        # .hhc entries are non-fatally skipped during TOC loading, so continue past them.
        sorted_hhc_entries = sorted(hhc_entries, key=lambda item: item.path.lower())
        planned_extracted_bytes = 0
        for planned_entry in sorted_hhc_entries:
            if planned_entry.section == 0:
                start = content_offset + planned_entry.offset
                end = start + planned_entry.length
                if planned_entry.offset < 0 or planned_entry.length < 0 or end > len(data):
                    continue
            elif planned_entry.section == 1:
                end = planned_entry.offset + planned_entry.length
                if planned_entry.offset < 0 or planned_entry.length < 0 or end > len(sec1_data):
                    continue
            else:
                break
            planned_extracted_bytes += planned_entry.length
            if planned_extracted_bytes > max_uncompressed:
                raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        total_extracted_bytes = 0

        def read_entry(entry: _DirEntry) -> bytes:
            nonlocal total_extracted_bytes
            if entry.section == 0:
                raw = _read_section0(data, content_offset, entry)
            elif entry.section == 1:
                end = entry.offset + entry.length
                if entry.offset < 0 or end > len(sec1_data):
                    raise ParseError(
                        ErrorCode.CORRUPT_DOCUMENT,
                        f"CHM compressed entry {entry.path!r} exceeds stream length",
                    )
                raw = sec1_data[entry.offset : end]
            else:
                raise ParseError(
                    ErrorCode.UNSUPPORTED_FORMAT,
                    f"CHM entry {entry.path!r} uses unsupported section {entry.section}",
                )
            total_extracted_bytes += len(raw)
            if total_extracted_bytes > max_uncompressed:
                raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
            return raw

        ordered: list[tuple[str, str | None]] = []
        seen_paths: set[str] = set()
        diagnostics: list[str] = []
        for hhc_entry in sorted_hhc_entries:
            hhc_base_dir = posixpath.dirname(_normalize_chm_path(hhc_entry.path))
            try:
                hhc_topics = _parse_hhc_topics(
                    read_entry(hhc_entry),
                    html_options,
                    base_dir=hhc_base_dir,
                )
            except ParseError as exc:
                if exc.code in (ErrorCode.UNSUPPORTED_ENCODING, ErrorCode.CORRUPT_DOCUMENT):
                    diagnostics.append(
                        f"skipped CHM TOC {hhc_entry.path[:200]!r}: {exc.code.value}"
                    )
                    hhc_topics = []
                else:
                    raise
            except Exception:
                diagnostics.append(
                    f"skipped CHM TOC {hhc_entry.path[:200]!r}: unexpected parse error"
                )
                hhc_topics = []
            for norm_path, title in hhc_topics:
                if norm_path in html_entries and norm_path not in seen_paths:
                    seen_paths.add(norm_path)
                    ordered.append((norm_path, title or None))

        for norm_path in sorted(html_entries):
            if norm_path not in seen_paths:
                seen_paths.add(norm_path)
                ordered.append((norm_path, None))

        # Fail fast on HTML topics in exact ordered execution order before BeautifulSoup parsing;
        # stop only on an actually-fatal invalid HTML entry that precedes a budget overflow.
        planned_extracted_bytes = total_extracted_bytes
        for norm_path, _ in ordered:
            planned_entry = html_entries[norm_path]
            if planned_entry.section == 0:
                start = content_offset + planned_entry.offset
                end = start + planned_entry.length
                if planned_entry.offset < 0 or planned_entry.length < 0 or end > len(data):
                    break
            elif planned_entry.section == 1:
                end = planned_entry.offset + planned_entry.length
                if planned_entry.offset < 0 or planned_entry.length < 0 or end > len(sec1_data):
                    break
            else:
                break
            planned_extracted_bytes += planned_entry.length
            if planned_extracted_bytes > max_uncompressed:
                raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        blocks: list[ParsedBlock] = []
        topic_count = 0
        for norm_path, toc_title in ordered:
            entry = html_entries[norm_path]
            topic_count += 1
            raw_html = read_entry(entry)
            html_text, _ = decode_html(raw_html, _promote_options_gb18030(raw_html, html_options))
            topic_blocks = parse_html_blocks(
                html_text,
                block_kind=LocatorKind.HELP_TOPIC,
                table_kind=LocatorKind.HELP_TABLE,
                page=topic_count,
                initial_heading=toc_title,
                fallback_heading=posixpath.basename(entry.path.replace("\\", "/")),
            )
            blocks.extend(topic_blocks)

        diagnostics.insert(0, f"{topic_count} topic(s) read")
        return ParsedDocument(
            blocks=blocks,
            source_name=source_name,
            format="chm",
            diagnostics=diagnostics,
        )


__all__ = ["ChmParser"]
