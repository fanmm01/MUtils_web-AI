"""Blind-review 1-to-1 regression tests for binary and Office parsers in docloc."""

from __future__ import annotations

import io
import math
import re
import struct
import time
import zipfile

import pytest
from docx import Document
from openpyxl import Workbook
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject

from docloc import (
    ErrorCode,
    LocatorKind,
    ParseError,
    ParseOptions,
    chunk_document,
    parse_bytes,
    verify_locator,
)
from docloc.parsers.doc import (
    _load_papx_lookup,
    _PapFlags,
    _PapxLookup,
    _parse_grpprl,
    _strip_field_instructions,
)

# ---------------------------------------------------------------------------
# Minimal binary fixture builders (self-contained)
# ---------------------------------------------------------------------------

_ENDOFCHAIN = 0xFFFFFFFE
_FREESECT = 0xFFFFFFFF
_FATSECT = 0xFFFFFFFD
_NOSTREAM = 0xFFFFFFFF


def _build_ole2(streams: dict[str, bytes]) -> bytes:
    """Build a minimal valid OLE2 compound file with regular (>=4096B) streams."""
    sector_size = 512
    padded: list[tuple[str, bytes, int]] = []
    for name, payload in streams.items():
        orig_len = len(payload)
        stored = payload if len(payload) >= 4096 else payload + b"\x00" * (4096 - len(payload))
        rem = len(stored) % sector_size
        if rem:
            stored += b"\x00" * (sector_size - rem)
        padded.append((name, stored, orig_len))

    data_sectors: list[bytes] = []
    stream_meta: list[tuple[str, int, int]] = []
    fat_entries: list[int] = [_ENDOFCHAIN]

    for name, stored, orig_len in padded:
        start_sec = len(fat_entries)
        n_sec = len(stored) // sector_size
        for i in range(n_sec):
            data_sectors.append(stored[i * sector_size : (i + 1) * sector_size])
            fat_entries.append(start_sec + i + 1 if i + 1 < n_sec else _ENDOFCHAIN)
        stream_meta.append((name, start_sec, orig_len))

    fat_sec_count = 1
    while math.ceil((len(fat_entries) + fat_sec_count) / 128) > fat_sec_count:
        fat_sec_count += 1
    fat_start = len(fat_entries)
    for _ in range(fat_sec_count):
        fat_entries.append(_FATSECT)
    while len(fat_entries) < fat_sec_count * 128:
        fat_entries.append(_FREESECT)

    fat_bytes = struct.pack(f"<{len(fat_entries)}I", *fat_entries)

    def dir_entry(
        name: str,
        obj_type: int,
        start_sec: int,
        size: int,
        *,
        right: int = _NOSTREAM,
        child: int = _NOSTREAM,
    ) -> bytes:
        utf16 = (name + "\x00").encode("utf-16-le")
        raw_name = utf16.ljust(64, b"\x00")
        return struct.pack(
            "<64sHBBIII16sIQQIIQ",
            raw_name,
            len(utf16),
            obj_type,
            1,
            _NOSTREAM,
            right,
            child,
            b"\x00" * 16,
            0,
            0,
            0,
            start_sec,
            size,
            0,
        )[:128]

    entries = [
        dir_entry("Root Entry", 5, _ENDOFCHAIN, 0, child=1 if stream_meta else _NOSTREAM)
    ]
    for idx, (name, start_sec, orig_len) in enumerate(stream_meta, start=1):
        right = idx + 1 if idx < len(stream_meta) else _NOSTREAM
        entries.append(dir_entry(name, 2, start_sec, max(orig_len, 4096), right=right))
    while len(entries) < 4:
        entries.append(b"\x00" * 128)
    dir_sector = b"".join(entries)

    difat = [fat_start + i for i in range(fat_sec_count)] + [_FREESECT] * (109 - fat_sec_count)
    header = struct.pack(
        "<8s16sHHHHHHIIIIIIIIII",
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
        b"\x00" * 16,
        0x003E,
        0x0003,
        0xFFFE,
        9,
        6,
        0,
        0,
        0,
        fat_sec_count,
        0,
        0,
        0x1000,
        _ENDOFCHAIN,
        0,
        _ENDOFCHAIN,
        0,
    ) + struct.pack("<109I", *difat)
    return header + dir_sector + b"".join(data_sectors) + fat_bytes


def _encode_encint(value: int) -> bytes:
    if value == 0:
        return b"\x00"
    parts: list[int] = []
    v = value
    while v > 0:
        parts.append(v & 0x7F)
        v >>= 7
    parts.reverse()
    return bytes(
        part | (0x80 if i < len(parts) - 1 else 0) for i, part in enumerate(parts)
    )


def _build_aliased_chm(
    *,
    payload: bytes,
    alias_entries: list[tuple[str, int, int, int]],
    sec1_stream: bytes | None = None,
) -> bytes:
    """Build a valid ITSF v3 CHM with arbitrary PMGL entries (allowing aliased offsets)."""
    sec0_buf = bytearray()
    pmgl_entries = list(alias_entries)

    if sec1_stream is not None:
        # Store uncompressed MS-LZX Type 3 block for section 1.
        word_buf = bytearray()
        bits = 0
        word = 0

        def write_bits(val: int, count: int) -> None:
            nonlocal bits, word
            for shift in range(count - 1, -1, -1):
                word = (word << 1) | ((val >> shift) & 1)
                bits += 1
                if bits == 16:
                    word_buf.extend(struct.pack("<H", word))
                    word = 0
                    bits = 0

        write_bits(0, 1)  # e8_flag
        write_bits(3, 3)  # Type 3 uncompressed
        write_bits(len(sec1_stream), 24)
        if bits:
            word_buf.extend(struct.pack("<H", word << (16 - bits)))
        word_buf.extend(struct.pack("<III", 1, 1, 1))
        word_buf.extend(sec1_stream)
        if len(sec1_stream) & 1:
            word_buf.append(0)
        comp = bytes(word_buf)
        ctrl = (
            struct.pack("<I4sIIII", 6, b"LZXC", 2, 2, 1, 0) + b"\x00\x00\x00\x00"
        )
        rt = struct.pack("<IIIIQQQQ", 2, 1, 8, 40, len(sec1_stream), len(comp), 0x8000, 0)
        sec0_meta = {
            "::DataSpace/Storage/MSCompressed/ControlData": ctrl,
            "::DataSpace/Storage/MSCompressed/Content": comp,
            "::DataSpace/Storage/MSCompressed/Transform/"
            "{7FC28940-9D31-11D0-9B27-00A0C91E9C7C}/InstanceData/ResetTable": rt,
            "::DataSpace/Storage/MSCompressed/Transform/List": (
                "{7FC28940-9D31-11D0-9B27-00A0C91E9C7C}".encode("utf-16-le")
            ),
        }
        for name, blob in sec0_meta.items():
            pmgl_entries.append((name, 0, len(sec0_buf), len(blob)))
            sec0_buf.extend(blob)
    else:
        sec0_buf.extend(payload)

    # Split PMGL entries across as many 4096-byte PMGL chunks as needed.
    chunk_size = 4096
    pmgl_chunks: list[bytes] = []
    cur_body = bytearray()
    for name, section, offset, length in sorted(pmgl_entries, key=lambda item: item[0].lower()):
        name_bytes = name.encode("utf-8")
        rec = (
            _encode_encint(len(name_bytes))
            + name_bytes
            + _encode_encint(section)
            + _encode_encint(offset)
            + _encode_encint(length)
        )
        if len(cur_body) + len(rec) + 20 > chunk_size:
            free = chunk_size - 20 - len(cur_body)
            pmgl_chunks.append(
                struct.pack("<4sIIii", b"PMGL", free, 0, -1, -1)
                + bytes(cur_body)
                + b"\x00" * free
            )
            cur_body = bytearray()
        cur_body.extend(rec)
    free = chunk_size - 20 - len(cur_body)
    pmgl_chunks.append(
        struct.pack("<4sIIii", b"PMGL", free, 0, -1, -1) + bytes(cur_body) + b"\x00" * free
    )

    num_chunks = len(pmgl_chunks)
    itsp_header = struct.pack(
        "<4sIIIIIIiiiiII",
        b"ITSP",
        1,
        84,
        10,
        chunk_size,
        2,
        1,
        -1,
        0,
        num_chunks - 1,
        -1,
        num_chunks,
        0x0409,
    ) + (b"\x00" * (84 - 52))
    dir_bytes = itsp_header + b"".join(pmgl_chunks)

    header_len = 96
    sec0_table_off = header_len
    sec0_table_len = 24
    dir_off = sec0_table_off + sec0_table_len
    dir_len = len(dir_bytes)
    content_off = dir_off + dir_len
    itsf_header = (
        struct.pack("<4sIIIII", b"ITSF", 3, header_len, 1, 0, 0x0409)
        + (b"\x00" * 32)
        + struct.pack("<QQQQQ", sec0_table_off, sec0_table_len, dir_off, dir_len, content_off)
    )
    return itsf_header + (b"\x00" * sec0_table_len) + dir_bytes + bytes(sec0_buf)


def _biff_rec(rec_id: int, payload: bytes) -> bytes:
    return struct.pack("<HH", rec_id, len(payload)) + payload


def _build_biff8_xls(sheet_name: str, cells: list[tuple[int, int, str | float]]) -> bytes:
    globals_bof = _biff_rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0005, 0, 0, 0, 0x0600))
    codepage = _biff_rec(0x0042, struct.pack("<H", 0x04B0))
    datemode = _biff_rec(0x0022, struct.pack("<H", 0))
    name_bytes = sheet_name.encode("utf-16-le")
    bs_len = 4 + len(struct.pack("<IBBBB", 0, 0, 0, len(sheet_name), 1) + name_bytes)
    eof = _biff_rec(0x000A, b"")
    sheet_off = len(globals_bof) + len(codepage) + len(datemode) + bs_len + len(eof)
    boundsheet = _biff_rec(
        0x0085, struct.pack("<IBBBB", sheet_off, 0, 0, len(sheet_name), 1) + name_bytes
    )

    sheet_recs = [_biff_rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0010, 0, 0, 0, 0x0600))]
    for row_idx, col_idx, val in cells:
        if isinstance(val, int | float):
            rec = _biff_rec(0x0203, struct.pack("<HHHd", row_idx, col_idx, 0, float(val)))
            sheet_recs.append(rec)
        elif val:
            u16 = val.encode("utf-16-le")
            sheet_recs.append(
                _biff_rec(0x0204, struct.pack("<HHHHB", row_idx, col_idx, 0, len(val), 1) + u16)
            )
    sheet_recs.append(eof)
    wb_stream = globals_bof + codepage + datemode + boundsheet + eof + b"".join(sheet_recs)
    return _build_ole2({"Workbook": wb_stream})


def _build_epub_custom(members: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        for name, content in members.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _make_sparse_xlsx(
    cells: list[tuple[str, object]],
    *,
    sheet_title: str = "Sheet",
    dim_override: str | None = None,
) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = sheet_title
    for ref, val in cells:
        ws[ref] = val
    buf = io.BytesIO()
    wb.save(buf)
    raw = buf.getvalue()
    if dim_override is None:
        return raw
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(raw), "r") as src,
        zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as dst,
    ):
        for info in src.infolist():
            blob = src.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                blob = re.sub(
                    rb'<dimension ref="[^"]*"/>',
                    f'<dimension ref="{dim_override}"/>'.encode(),
                    blob,
                )
            dst.writestr(info, blob)
    return out.getvalue()


# ---------------------------------------------------------------------------
# B-P0-10: DOC nested sprmPHugePapx amplification + SPRM step budget
# ---------------------------------------------------------------------------


def test_b_p0_10_doc_huge_papx_blocks_nesting_memoizes_and_bounds_steps() -> None:
    # 1. Nested sprmPHugePapx inside Data stream (depth == 1) must NOT recurse further.
    level2_prls = struct.pack("<HB", 0x2416, 1)  # would set in_table=True if depth >= 2 allowed
    level1_off = 0
    level2_off = 2 + 6  # after level1 header (2B) + 1 sprmPHugePapx (6B)
    level1_prls = struct.pack("<HI", 0x6646, level2_off)
    data_nested = (
        struct.pack("<H", len(level1_prls))
        + level1_prls
        + struct.pack("<H", len(level2_prls))
        + level2_prls
    )
    outer_ref = struct.pack("<HI", 0x6646, level1_off)
    flags = _parse_grpprl(outer_ref, lambda: data_nested)
    assert flags == _PapFlags(in_table=False, is_ttp=False, itap=0)

    # 2. Single-level sprmPHugePapx delta preserves prior outer flags while updating targeted ones.
    partial_huge = struct.pack("<HB", 0x2417, 1)  # only sets is_ttp=True
    data_partial = struct.pack("<H", len(partial_huge)) + partial_huge
    outer_partial = struct.pack("<HBiHI", 0x2416, 1, 0, 0x6646, 0)
    # Build clean outer: sprmPFInTable=1 (3B), sprmPItap=2 (6B), sprmPHugePapx(0) (6B).
    outer_partial = (
        struct.pack("<HB", 0x2416, 1)
        + struct.pack("<Hi", 0x6649, 2)
        + struct.pack("<HI", 0x6646, 0)
    )
    assert _parse_grpprl(outer_partial, lambda: data_partial) == _PapFlags(
        in_table=True, is_ttp=True, itap=2
    )

    # 3. 20 FKP entries referencing 200 nested sprmPHugePapx calls in Data completes fast (< 0.2s).
    # Build 1 FKP page with 20 paragraphs, each referencing a 200-entry chain in Data.
    huge_payload_leaf = struct.pack("<HB", 0x2416, 1) * 400
    leaf_off = 0
    chain_off = 2 + len(huge_payload_leaf)
    chain_payload = struct.pack("<HI", 0x6646, leaf_off) * 200
    bomb_data = (
        struct.pack("<H", len(huge_payload_leaf))
        + huge_payload_leaf
        + struct.pack("<H", len(chain_payload))
        + chain_payload
    )
    # Each PapxInFkp calls sprmPHugePapx(chain_off) 20 times on the same FKP page.
    wd = bytearray(512)
    cpara = 20
    wd[511] = cpara
    for i in range(cpara + 1):
        struct.pack_into("<I", wd, i * 4, i * 10)
    bx_base = 4 * (cpara + 1)
    prl_outer = struct.pack("<HI", 0x6646, chain_off) * 20
    grp = struct.pack("<H", 0) + prl_outer
    rec = bytes([0, len(grp) // 2]) + grp
    papx_off = 510 - len(rec)
    if papx_off % 2 == 1:
        papx_off -= 1
    wd[papx_off : papx_off + len(rec)] = rec
    for i in range(cpara):
        wd[bx_base + i * 13] = papx_off // 2
    plc = struct.pack("<III", 0, cpara * 10, 0)

    t0 = time.perf_counter()
    lookup = _load_papx_lookup(bytes(wd), plc, lambda: bomb_data, 0, len(plc))
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.2
    assert lookup.lookup(5) == _PapFlags(in_table=False, is_ttp=False, itap=0)

    # 4. Overlapping distinct (data_off, cb_huge) huge-papx offsets exceeding SPRM-step budget
    #    must fail closed rapidly with FILE_TOO_LARGE.
    # Craft Data where every 3-byte stride holds 0x0B00 (cb_huge=2816) + 1-byte operand -> valid
    # 3-byte SPRM (opcode 0x0B00 has spra=0, operand_size=1) AND valid cb_huge header!
    overlap_data = struct.pack("<HB", 0x0B00, 0) * 1500  # 4500 bytes
    # Build multiple FKP pages each calling distinct overlapping offsets in overlap_data.
    num_pages = 3
    wd_bomb = bytearray(512 * num_pages)
    plc_fcs: list[int] = [0]
    plc_pns: list[int] = []
    offset_cursor = 0
    for pg in range(num_pages):
        fkp = bytearray(512)
        fkp[511] = 1
        struct.pack_into("<II", fkp, 0, pg * 100, (pg + 1) * 100)
        # Fit 70 distinct sprmPHugePapx refs (420 bytes) per page -> 210 * ~938 = ~197k SPRM steps.
        prls = b"".join(
            struct.pack("<HI", 0x6646, (offset_cursor + k) * 3) for k in range(70)
        )
        offset_cursor += 70
        grp_b = struct.pack("<H", 0) + prls
        rec_b = bytes([0, len(grp_b) // 2]) + grp_b
        off_b = 510 - len(rec_b)
        if off_b % 2 == 1:
            off_b -= 1
        fkp[off_b : off_b + len(rec_b)] = rec_b
        fkp[8] = off_b // 2
        wd_bomb[pg * 512 : (pg + 1) * 512] = fkp
        plc_fcs.append((pg + 1) * 100)
        plc_pns.append(pg)
    plc_bomb = struct.pack(f"<{len(plc_fcs)}I", *plc_fcs) + struct.pack(
        f"<{len(plc_pns)}I", *plc_pns
    )

    t1 = time.perf_counter()
    with pytest.raises(ParseError) as exc:
        _load_papx_lookup(bytes(wd_bomb), plc_bomb, lambda: overlap_data, 0, len(plc_bomb))
    assert exc.value.code == ErrorCode.FILE_TOO_LARGE
    assert time.perf_counter() - t1 < 0.2


# ---------------------------------------------------------------------------
# B-P0-11: DOC _PapxLookup O(log M) disjoint intervals & O(N) field stripping
# ---------------------------------------------------------------------------


def test_b_p0_11_papx_lookup_disjoint_and_field_strip_linear() -> None:
    # 1. Exact overlap semantics: inner/later span wins over enclosing span.
    in_tbl = _PapFlags(in_table=True, itap=1)
    plain = _PapFlags(in_table=False, itap=0)
    ttp = _PapFlags(in_table=True, is_ttp=True, itap=1)

    lookup = _PapxLookup([(0, 100, in_tbl), (10, 20, plain)])
    assert lookup.lookup(-1) is None
    assert lookup.lookup(0) == in_tbl
    assert lookup.lookup(9) == in_tbl
    assert lookup.lookup(10) == plain
    assert lookup.lookup(15) == plain
    assert lookup.lookup(20) == in_tbl
    assert lookup.lookup(50) == in_tbl
    assert lookup.lookup(100) is None

    # Same-start inner span wins over enclosing span; later identical span wins.
    same_start = _PapxLookup([(0, 100, in_tbl), (0, 20, plain), (0, 20, ttp)])
    assert same_start.lookup(10) == ttp
    assert same_start.lookup(50) == in_tbl

    # 2. Adversarial wide span (0, 0x7FFFFFFF) + 4,000 inner spans + 40,000 lookups must be fast.
    spans = [(0, 0x7FFFFFFF, in_tbl)]
    for i in range(4000):
        spans.append((i * 10 + 1, i * 10 + 5, plain))
    t0 = time.perf_counter()
    big_lookup = _PapxLookup(spans)
    hits = 0
    for fc in range(0, 40000):
        res = big_lookup.lookup(fc)
        if res is not None and res.in_table:
            hits += 1
    elapsed_lookup = time.perf_counter() - t0
    assert elapsed_lookup < 0.35
    assert hits == 40000 - 4000 * 4

    # 3. Deeply nested Word fields (4,000 levels) must strip in linear O(N) time (< 0.15s).
    depth = 4000
    nested_text = "A" + ("\x13F" * depth) + "\x14KEEP" + ("\x15" * depth) + "Z"
    chars = [(ch, idx) for idx, ch in enumerate(nested_text)]
    t1 = time.perf_counter()
    stripped, unclosed = _strip_field_instructions(chars)
    elapsed_strip = time.perf_counter() - t1
    assert elapsed_strip < 0.15
    assert unclosed is False
    assert "".join(ch for ch, _ in stripped) == "AZ"


# ---------------------------------------------------------------------------
# B-P0-12: CHM cumulative extracted-bytes cap across aliased PMGL entries
# ---------------------------------------------------------------------------


def test_b_p0_12_chm_aliased_entries_respect_cumulative_byte_limit() -> None:
    # 200 PMGL entries pointing to the SAME 9 KB Section-0 HTML (~1.8 MB > ~1.36 MB limit).
    html_payload = b"<html><body>" + b"<p>item</p>" * 800 + b"</body></html>"
    assert len(html_payload) > 8500
    aliases = [(f"/t{i:03d}.htm", 0, 0, len(html_payload)) for i in range(200)]
    chm_sec0 = _build_aliased_chm(payload=html_payload, alias_entries=aliases)
    assert len(chm_sec0) < 25_000

    t0 = time.perf_counter()
    with pytest.raises(ParseError) as exc0:
        parse_bytes(chm_sec0, kind="chm", source_name="aliased_sec0.chm")
    assert exc0.value.code == ErrorCode.FILE_TOO_LARGE
    assert time.perf_counter() - t0 < 0.25

    # 200 PMGL entries aliasing the SAME 9 KB Section-1 compressed slice.
    sec1_aliases = [(f"/c{i:03d}.htm", 1, 0, len(html_payload)) for i in range(200)]
    chm_sec1 = _build_aliased_chm(
        payload=b"", alias_entries=sec1_aliases, sec1_stream=html_payload
    )
    t1 = time.perf_counter()
    with pytest.raises(ParseError) as exc1:
        parse_bytes(chm_sec1, kind="chm", source_name="aliased_sec1.chm")
    assert exc1.value.code == ErrorCode.FILE_TOO_LARGE
    assert time.perf_counter() - t1 < 0.25

    # Cumulative .hhc + HTML bytes exceeding a tighter max_bytes limit also fails closed.
    small_html = b"<p>" + b"x" * 1000 + b"</p>"
    hhc_payload = (
        b'<html><body><object type="text/sitemap">'
        b'<param name="Name" value="T"><param name="Local" value="a.htm">'
        b"</object>" + b" " * 1000 + b"</body></html>"
    )
    combined_payload = small_html + hhc_payload
    hhc_aliases = [
        (f"/toc{i:02d}.hhc", 0, len(small_html), len(hhc_payload)) for i in range(80)
    ] + [("/a.htm", 0, 0, len(small_html))]
    chm_hhc = _build_aliased_chm(payload=combined_payload, alias_entries=hhc_aliases)
    with pytest.raises(ParseError) as exc_hhc:
        parse_bytes(chm_hhc, kind="chm", options=ParseOptions(max_bytes=len(chm_hhc) + 512))
    assert exc_hhc.value.code == ErrorCode.FILE_TOO_LARGE


# ---------------------------------------------------------------------------
# B-P0-13 + B-P1-01: EPUB XML entity/DTD bombs & encryption.xml DRM bypass
# ---------------------------------------------------------------------------


def test_b_p0_13_epub_rejects_dtd_bombs_in_container_opf_ncx_and_allows_external_ncx_doctype() -> (
    None
):
    entity_defs = (
        '<!ENTITY e0 "AAAAAAAAAA">'
        '<!ENTITY e1 "&e0;&e0;&e0;&e0;&e0;&e0;&e0;&e0;&e0;&e0;">'
        '<!ENTITY e2 "&e1;&e1;&e1;&e1;&e1;&e1;&e1;&e1;&e1;&e1;">'
        '<!ENTITY e3 "&e2;&e2;&e2;&e2;&e2;&e2;&e2;&e2;&e2;&e2;">'
        '<!ENTITY e4 "&e3;&e3;&e3;&e3;&e3;&e3;&e3;&e3;&e3;&e3;">'
        '<!ENTITY e5 "&e4;&e4;&e4;&e4;&e4;&e4;&e4;&e4;&e4;&e4;">'
    )
    base_container = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    base_opf = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Book</dc:title></metadata>'
        '<manifest>'
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        '<item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
        "</manifest>"
        '<spine toc="ncx"><itemref idref="ch1"/></spine></package>'
    )
    base_ch1 = "<html xmlns='http://www.w3.org/1999/xhtml'><body><p>Body text</p></body></html>"

    # 1. Entity bomb in META-INF/container.xml -> CORRUPT_DOCUMENT.
    bad_container_epub = _build_epub_custom(
        {
            "META-INF/container.xml": (
                f'<?xml version="1.0"?><!DOCTYPE container [{entity_defs}]>'
                '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles>'
                "</container>"
            ),
            "OEBPS/content.opf": base_opf,
            "OEBPS/ch1.xhtml": base_ch1,
        }
    )
    with pytest.raises(ParseError) as exc1:
        parse_bytes(bad_container_epub, kind="epub")
    assert exc1.value.code == ErrorCode.CORRUPT_DOCUMENT

    # 2. Entity bomb in OEBPS/content.opf -> CORRUPT_DOCUMENT.
    bad_opf_epub = _build_epub_custom(
        {
            "META-INF/container.xml": base_container,
            "OEBPS/content.opf": (
                f'<?xml version="1.0"?><!DOCTYPE package [{entity_defs}]>'
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<dc:title>&e5;</dc:title></metadata>"
                '<manifest><item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
                '</manifest><spine><itemref idref="ch1"/></spine></package>'
            ),
            "OEBPS/ch1.xhtml": base_ch1,
        }
    )
    with pytest.raises(ParseError) as exc2:
        parse_bytes(bad_opf_epub, kind="epub")
    assert exc2.value.code == ErrorCode.CORRUPT_DOCUMENT

    # 3. Entity bomb in toc.ncx (UTF-8 and UTF-16LE BOM) -> CORRUPT_DOCUMENT.
    bad_ncx_xml = (
        f'<?xml version="1.0"?><!DOCTYPE ncx [{entity_defs}]>'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
        '<navPoint id="p1"><navLabel><text>&e5;</text></navLabel>'
        '<content src="ch1.xhtml"/></navPoint></navMap></ncx>'
    )
    for ncx_payload in (bad_ncx_xml.encode("utf-8"), bad_ncx_xml.encode("utf-16")):
        bad_ncx_epub = _build_epub_custom(
            {
                "META-INF/container.xml": base_container,
                "OEBPS/content.opf": base_opf,
                "OEBPS/toc.ncx": ncx_payload,
                "OEBPS/ch1.xhtml": base_ch1,
            }
        )
        with pytest.raises(ParseError) as exc3:
            parse_bytes(bad_ncx_epub, kind="epub")
        assert exc3.value.code == ErrorCode.CORRUPT_DOCUMENT

    # 4. Internal DTD subset without ENTITY in toc.ncx -> CORRUPT_DOCUMENT.
    internal_subset_ncx = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" '
        '"http://www.daisy.org/z3986/2005/ncx-2005-1.dtd" [<!ELEMENT ncx ANY>]>'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap/></ncx>'
    )
    with pytest.raises(ParseError) as exc4:
        parse_bytes(
            _build_epub_custom(
                {
                    "META-INF/container.xml": base_container,
                    "OEBPS/content.opf": base_opf,
                    "OEBPS/toc.ncx": internal_subset_ncx,
                    "OEBPS/ch1.xhtml": base_ch1,
                }
            ),
            kind="epub",
        )
    assert exc4.value.code == ErrorCode.CORRUPT_DOCUMENT

    # 5. Harmless external-only EPUB 2 NCX DOCTYPE parses cleanly with TOC heading intact.
    good_ncx = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" '
        '"http://www.daisy.org/z3986/2005/ncx-2005-1.dtd">'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
        '<navPoint id="p1"><navLabel><text>Chapter One</text></navLabel>'
        '<content src="ch1.xhtml"/></navPoint></navMap></ncx>'
    )
    doc = parse_bytes(
        _build_epub_custom(
            {
                "META-INF/container.xml": base_container,
                "OEBPS/content.opf": base_opf,
                "OEBPS/toc.ncx": good_ncx,
                "OEBPS/ch1.xhtml": base_ch1,
            }
        ),
        kind="epub",
    )
    assert len(doc.blocks) == 1
    assert doc.blocks[0].heading == "Chapter One"
    assert doc.blocks[0].text == "Body text"


def test_b_p1_01_epub_drm_cannot_be_bypassed_by_keyinfo_or_non_font_obfuscation() -> None:
    base_members = {
        "META-INF/container.xml": (
            '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles>'
            "</container>"
        ),
        "OEBPS/content.opf": (
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            "<manifest>"
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            '<item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine toc="ncx"><itemref idref="ch1"/></spine></package>'
        ),
        "OEBPS/nav.xhtml": (
            '<html><body><nav epub:type="toc"><a href="text/ch1.xhtml">Ch 1</a></nav></body></html>'
        ),
        "OEBPS/toc.ncx": (
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>'
            '<navPoint id="p1"><navLabel><text>Ch 1</text></navLabel>'
            '<content src="text/ch1.xhtml"/></navPoint></navMap></ncx>'
        ),
        "OEBPS/text/ch1.xhtml": "<html><body><p>Visible text</p></body></html>",
        "OEBPS/fonts/body.woff2": b"wOF2font",
    }

    # 1. Nested <KeyInfo><EncryptedKey><EncryptionMethod Algorithm="...embedding"/> must NOT
    #    override outer AES algorithm on ch1.xhtml.
    keyinfo_bypass_xml = """<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
        xmlns:enc="http://www.w3.org/2001/04/xmlenc#"
        xmlns:ds="http://www.w3.org/2000/09/xmldsig#">
      <enc:EncryptedData>
        <enc:EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>
        <ds:KeyInfo>
          <enc:EncryptedKey>
            <enc:EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>
          </enc:EncryptedKey>
        </ds:KeyInfo>
        <enc:CipherData><enc:CipherReference URI="OEBPS/text/ch1.xhtml"/></enc:CipherData>
      </enc:EncryptedData>
    </encryption>"""
    with pytest.raises(ParseError) as exc_ki:
        parse_bytes(
            _build_epub_custom({**base_members, "META-INF/encryption.xml": keyinfo_bypass_xml}),
            kind="epub",
        )
    assert exc_ki.value.code == ErrorCode.ENCRYPTED_DOCUMENT

    # 2. Font-obfuscation algorithm on non-font targets (XHTML, OPF, NCX, Nav) must NOT be exempt.
    for target_uri in (
        "OEBPS/text/ch1.xhtml",
        "OEBPS/content.opf",
        "OEBPS/toc.ncx",
        "OEBPS/nav.xhtml",
    ):
        non_font_enc = f"""<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
            xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
          <enc:EncryptedData>
            <enc:EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>
            <enc:CipherData><enc:CipherReference URI="{target_uri}"/></enc:CipherData>
          </enc:EncryptedData>
        </encryption>"""
        with pytest.raises(ParseError) as exc_nf:
            parse_bytes(
                _build_epub_custom({**base_members, "META-INF/encryption.xml": non_font_enc}),
                kind="epub",
            )
        assert exc_nf.value.code == ErrorCode.ENCRYPTED_DOCUMENT, target_uri

    # 3. Genuine font obfuscation on a real font file (.woff2) still parses cleanly.
    font_enc = """<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
        xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
      <enc:EncryptedData>
        <enc:EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>
        <enc:CipherData><enc:CipherReference URI="OEBPS/fonts/body.woff2"/></enc:CipherData>
      </enc:EncryptedData>
    </encryption>"""
    doc = parse_bytes(
        _build_epub_custom({**base_members, "META-INF/encryption.xml": font_enc}),
        kind="epub",
    )
    assert [b.text for b in doc.blocks] == ["Visible text"]


# ---------------------------------------------------------------------------
# B-P0-14 + B-P1-02 + B-P1-06: XLSX / XLS sparse grid bombs, stale dimension, blank sheet name
# ---------------------------------------------------------------------------


def test_b_p0_14_xlsx_and_xls_sparse_grid_bombs_fail_fast() -> None:
    import importlib

    # Warm optional parser modules so timing measures parsing, not cold venv import I/O.
    importlib.import_module("openpyxl")
    importlib.import_module("xlrd")

    # 1. XLSX XFD1000 and XFD1048576 fail fast (< 0.5s) with FILE_TOO_LARGE.
    for ref in ("XFD1000", "XFD1048576"):
        sparse_xlsx = _make_sparse_xlsx([(ref, "boom")])
        t0 = time.perf_counter()
        with pytest.raises(ParseError) as exc:
            parse_bytes(sparse_xlsx, kind="xlsx", source_name=f"{ref}.xlsx")
        assert exc.value.code == ErrorCode.FILE_TOO_LARGE
        assert time.perf_counter() - t0 < 0.5, ref

    # 2. XLS (10000, 255) in a ~5.6 KB file fails fast (< 0.5s) with FILE_TOO_LARGE.
    sparse_xls = _build_biff8_xls("Sparse", [(9999, 254, 1.0)])
    assert len(sparse_xls) < 8192
    t1 = time.perf_counter()
    with pytest.raises(ParseError) as exc_xls:
        parse_bytes(sparse_xls, kind="xls", source_name="sparse.xls")
    assert exc_xls.value.code == ErrorCode.FILE_TOO_LARGE
    assert time.perf_counter() - t1 < 0.5


def test_b_p1_02_xlsx_stale_dimension_does_not_truncate_or_blow_up() -> None:
    # Stale too-small <dimension ref="A1"/> must NOT truncate cells outside A1.
    stale_small = _make_sparse_xlsx(
        [
            ("A1", "k"),
            ("B1", "v"),
            ("C1", "note"),
            ("A2", "host"),
            ("B2", "127.0.0.1"),
            ("C3", "extra"),
        ],
        sheet_title="Config",
        dim_override="A1",
    )
    doc = parse_bytes(stale_small, kind="xlsx", source_name="stale.xlsx")
    assert len(doc.blocks) == 1
    assert doc.blocks[0].rows is not None
    assert [r.cells for r in doc.blocks[0].rows] == [
        ("k", "v", "note"),
        ("host", "127.0.0.1"),
        ("", "", "extra"),
    ]
    assert doc.blocks[0].locator.cell_range == "A1:C3"

    # Stale overly large <dimension ref="A1:XFD1048576"/> on a 2-row sheet still parses cleanly.
    stale_huge = _make_sparse_xlsx(
        [("A1", "h1"), ("B1", "h2"), ("A2", "v1"), ("B2", "v2")],
        sheet_title="Small",
        dim_override="A1:XFD1048576",
    )
    t0 = time.perf_counter()
    doc_huge = parse_bytes(stale_huge, kind="xlsx", source_name="stale_huge.xlsx")
    assert time.perf_counter() - t0 < 0.2
    assert len(doc_huge.blocks) == 1
    assert doc_huge.blocks[0].locator.cell_range == "A1:B2"


def test_b_p1_06_whitespace_sheet_names_and_csv_source_names() -> None:
    # 1. XLSX whitespace-only sheet name -> normalized fallback "Sheet 1".
    ws_xlsx = _make_sparse_xlsx(
        [("A1", "k"), ("B1", "v"), ("A2", "1"), ("B2", "2")],
        sheet_title="   ",
    )
    doc_xlsx = parse_bytes(ws_xlsx, kind="xlsx", source_name="blank_title.xlsx")
    assert len(doc_xlsx.blocks) == 1
    assert doc_xlsx.blocks[0].locator.sheet == "Sheet 1"
    assert doc_xlsx.blocks[0].heading == "Sheet 1"

    # 2. XLS whitespace-only sheet name -> normalized fallback "Sheet 1".
    ws_xls = _build_biff8_xls("   ", [(0, 0, "k"), (0, 1, "v"), (1, 0, "1"), (1, 1, "2")])
    doc_xls = parse_bytes(ws_xls, kind="xls", source_name="blank_title.xls")
    assert len(doc_xls.blocks) == 1
    assert doc_xls.blocks[0].locator.sheet == "Sheet 1"
    assert doc_xls.blocks[0].heading == "Sheet 1"

    # 3. CSV / TSV whitespace-only stem source_name -> fallback "CSV" / "TSV" (no ValueError).
    csv_doc = parse_bytes(b"k,v\n1,2\n", kind="csv", source_name="   .csv")
    assert len(csv_doc.blocks) == 1
    assert csv_doc.blocks[0].locator.sheet == "CSV"

    tsv_doc = parse_bytes(b"k\tv\n1\t2\n", kind="tsv", source_name="   .tsv")
    assert len(tsv_doc.blocks) == 1
    assert tsv_doc.blocks[0].locator.sheet == "TSV"


# ---------------------------------------------------------------------------
# B-P0-16: PDF shared-stream fan-out & FlateDecode bomb fail fast
# ---------------------------------------------------------------------------


def test_b_p0_16_pdf_shared_stream_and_flate_bomb_fail_fast() -> None:
    def make_font() -> DictionaryObject:
        return DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )

    # 1. 300-page PDF (~49 KB) sharing one compressed /Contents stream (~1.65M chars).
    w1 = PdfWriter()
    font_ref = w1._add_object(make_font())
    shared_stream = DecodedStreamObject()
    shared_stream.set_data(
        ("BT /F1 12 Tf " + "(hello world 1234567890) Tj " * 250 + "ET").encode("ascii")
    )
    shared_ref = w1._add_object(shared_stream.flate_encode())
    for _ in range(300):
        page = w1.add_blank_page(width=500, height=500)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        page[NameObject("/Contents")] = shared_ref
    buf1 = io.BytesIO()
    w1.write(buf1)
    shared_pdf = buf1.getvalue()
    assert len(shared_pdf) < 60_000

    t0 = time.perf_counter()
    with pytest.raises(ParseError) as exc_shared:
        parse_bytes(shared_pdf, kind="pdf", source_name="shared300.pdf")
    assert exc_shared.value.code == ErrorCode.FILE_TOO_LARGE
    assert time.perf_counter() - t0 < 0.5

    # 2. ~19 KB PDF with a 6.4 MB FlateDecode /Contents stream.
    w2 = PdfWriter()
    p2 = w2.add_blank_page(width=500, height=500)
    p2[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): make_font()})}
    )
    bomb_stream = DecodedStreamObject()
    bomb_stream.set_data(
        b"BT /F1 12 Tf "
        + (b"(AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA) Tj\n" * 115_000)
        + b"ET"
    )
    p2[NameObject("/Contents")] = w2._add_object(bomb_stream.flate_encode())
    buf2 = io.BytesIO()
    w2.write(buf2)
    flate_pdf = buf2.getvalue()
    assert len(flate_pdf) < 25_000

    t1 = time.perf_counter()
    with pytest.raises(ParseError) as exc_flate:
        parse_bytes(flate_pdf, kind="pdf", source_name="flate_bomb.pdf")
    assert exc_flate.value.code == ErrorCode.FILE_TOO_LARGE
    assert time.perf_counter() - t1 < 0.5

    # 3. FlateDecode bomb hidden inside a /Form XObject stream also fails fast.
    w3 = PdfWriter()
    p3 = w3.add_blank_page(width=500, height=500)
    form_stream = DecodedStreamObject()
    form_stream[NameObject("/Type")] = NameObject("/XObject")
    form_stream[NameObject("/Subtype")] = NameObject("/Form")
    form_stream.set_data(
        b"BT /F1 12 Tf "
        + (b"(BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB) Tj\n" * 115_000)
        + b"ET"
    )
    form_ref = w3._add_object(form_stream.flate_encode())
    p3[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): make_font()}),
            NameObject("/XObject"): DictionaryObject({NameObject("/Fm1"): form_ref}),
        }
    )
    tiny_contents = DecodedStreamObject()
    tiny_contents.set_data(b"/Fm1 Do")
    p3[NameObject("/Contents")] = w3._add_object(tiny_contents)
    buf3 = io.BytesIO()
    w3.write(buf3)

    t2 = time.perf_counter()
    with pytest.raises(ParseError) as exc_form:
        parse_bytes(buf3.getvalue(), kind="pdf", source_name="form_bomb.pdf")
    assert exc_form.value.code == ErrorCode.FILE_TOO_LARGE
    assert time.perf_counter() - t2 < 0.5


# ---------------------------------------------------------------------------
# B-P1-05: DOCX table cell bare CR (&#13;) normalization
# ---------------------------------------------------------------------------


def test_b_p1_05_docx_table_cell_bare_cr_normalizes_cleanly() -> None:
    doc = Document()
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Key"
    tbl.cell(0, 1).text = "Value"
    tbl.cell(1, 0).text = "ERR-1"
    tbl.cell(1, 1).text = "PLACEHOLDER_CR"
    raw_buf = io.BytesIO()
    doc.save(raw_buf)

    patched_buf = io.BytesIO()
    replaced = False
    with (
        zipfile.ZipFile(io.BytesIO(raw_buf.getvalue()), "r") as src,
        zipfile.ZipFile(patched_buf, "w", compression=zipfile.ZIP_DEFLATED) as dst,
    ):
        for info in src.infolist():
            blob = src.read(info.filename)
            if info.filename == "word/document.xml":
                new_blob = blob.replace(b"PLACEHOLDER_CR", b"LineOne&#13;LineTwo", 1)
                assert new_blob != blob
                blob = new_blob
                replaced = True
            dst.writestr(info, blob)
    assert replaced

    parsed = parse_bytes(patched_buf.getvalue(), kind="docx", source_name="bare_cr.docx")
    tables = [b for b in parsed.blocks if b.locator.kind == LocatorKind.WORD_TABLE]
    assert len(tables) == 1
    assert tables[0].rows is not None
    assert tables[0].rows[1].cells == ("ERR-1", "LineOne LineTwo")
    for chunk in chunk_document(parsed, table_mode="row"):
        verify_locator(chunk, parsed)


# ---------------------------------------------------------------------------
# Wave 4B R-1: CHM fail-fast pre-check with corrupt .hhc and unsorted bad .htm
# ---------------------------------------------------------------------------


def test_r1_chm_fail_fast_precheck_survives_corrupt_hhc_and_unsorted_bad_html(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import docloc.parsers.chm as chm_mod

    html_payload = b"<html><body>" + b"<p>topic</p>" * 800 + b"</body></html>"
    assert len(html_payload) > 8500

    parse_calls = 0
    orig_parse_html_blocks = chm_mod.parse_html_blocks

    def counting_parse_html_blocks(*args: object, **kwargs: object) -> object:
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse_html_blocks(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(chm_mod, "parse_html_blocks", counting_parse_html_blocks)

    # 1. One corrupt (OOB) .hhc + 200 aliased valid .htm entries -> fails BEFORE parsing any HTML.
    aliases_corrupt_hhc = [("/00_broken.hhc", 0, 999_999, 512)] + [
        (f"/t{i:03d}.htm", 0, 0, len(html_payload)) for i in range(200)
    ]
    chm_bad_hhc = _build_aliased_chm(payload=html_payload, alias_entries=aliases_corrupt_hhc)
    parse_calls = 0
    t0 = time.perf_counter()
    with pytest.raises(ParseError) as exc1:
        parse_bytes(chm_bad_hhc, kind="chm", source_name="corrupt_hhc_bomb.chm")
    assert exc1.value.code == ErrorCode.FILE_TOO_LARGE
    assert parse_calls == 0
    assert time.perf_counter() - t0 < 0.25

    # 2. One corrupt (OOB) .hhc + 80 aliased valid .hhc entries exceeding tighter max_bytes.
    small_html = b"<p>ok</p>"
    hhc_payload = (
        b'<html><body><object type="text/sitemap">'
        b'<param name="Name" value="T"><param name="Local" value="a.htm">'
        b"</object>" + b" " * 1000 + b"</body></html>"
    )
    hhc_combined = small_html + hhc_payload
    hhc_bomb_entries = (
        [("/00_bad.hhc", 0, 999_999, 128)]
        + [(f"/toc{i:02d}.hhc", 0, len(small_html), len(hhc_payload)) for i in range(80)]
        + [("/a.htm", 0, 0, len(small_html))]
    )
    chm_hhc_bomb = _build_aliased_chm(payload=hhc_combined, alias_entries=hhc_bomb_entries)
    with pytest.raises(ParseError) as exc2:
        parse_bytes(
            chm_hhc_bomb,
            kind="chm",
            options=ParseOptions(max_bytes=len(chm_hhc_bomb) + 512),
        )
    assert exc2.value.code == ErrorCode.FILE_TOO_LARGE

    # 3. Corrupt /000_bad.htm FIRST in PMGL order, while .hhc TOC orders 350 valid /t000..t349.htm
    #    before it (exceeding max_uncompressed) -> ordered pre-check MUST fail fast BEFORE HTML.
    toc_items = "".join(
        f'<object type="text/sitemap"><param name="Name" value="T{i}">'
        f'<param name="Local" value="t{i:03d}.htm"></object>'
        for i in range(350)
    )
    toc_payload = f"<html><body>{toc_items}</body></html>".encode()
    reordered_payload = html_payload + toc_payload
    aliases_reordered_bad = (
        [("/000_bad.htm", 0, 999_999, 512)]
        + [("/toc.hhc", 0, len(html_payload), len(toc_payload))]
        + [(f"/t{i:03d}.htm", 0, 0, len(html_payload)) for i in range(350)]
    )
    chm_reordered_bad = _build_aliased_chm(
        payload=reordered_payload, alias_entries=aliases_reordered_bad
    )
    parse_calls = 0
    t1 = time.perf_counter()
    with pytest.raises(ParseError) as exc3:
        parse_bytes(
            chm_reordered_bad,
            kind="chm",
            source_name="reordered_bad_html.chm",
            options=ParseOptions(max_bytes=len(chm_reordered_bad) + 1024),
        )
    assert exc3.value.code == ErrorCode.FILE_TOO_LARGE
    assert parse_calls == 0
    assert time.perf_counter() - t1 < 0.25

    # 4. Corrupt /000_bad.htm that genuinely comes FIRST in ordered execution still reports CORRUPT.
    aliases_early_bad = [("/000_bad.htm", 0, 999_999, 512)] + [
        (f"/a{i:03d}.htm", 0, 0, len(html_payload)) for i in range(200)
    ]
    chm_early_bad = _build_aliased_chm(payload=html_payload, alias_entries=aliases_early_bad)
    with pytest.raises(ParseError) as exc4:
        parse_bytes(chm_early_bad, kind="chm", source_name="early_bad_html.chm")
    assert exc4.value.code == ErrorCode.CORRUPT_DOCUMENT


# ---------------------------------------------------------------------------
# Wave 4B R-2 & R-3: PDF Form XObject Do DAG amplification, depth, visitor_text
# ---------------------------------------------------------------------------


def _make_pdf_font() -> DictionaryObject:
    return DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )


def _make_pdf_form(
    writer: PdfWriter,
    data: bytes,
    resources: DictionaryObject | None = None,
    *,
    compress: bool = False,
) -> object:
    form = DecodedStreamObject()
    form[NameObject("/Type")] = NameObject("/XObject")
    form[NameObject("/Subtype")] = NameObject("/Form")
    if resources is not None:
        form[NameObject("/Resources")] = resources
    form.set_data(data)
    return writer._add_object(form.flate_encode() if compress else form)


def test_r2_pdf_form_xobject_do_fanout_dag_cycle_inherited_and_visitor_text() -> None:
    # 1. Single-page /Form Do fan-out: 1 tiny 5 KB Form invoked 200x (~1 MB > 512 KB floor).
    w_fan = PdfWriter()
    font_ref = w_fan._add_object(_make_pdf_font())
    form_res = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    fm_payload = b"BT /F1 12 Tf " + (b"(hello world 1234567890) Tj " * 180) + b"ET"
    assert len(fm_payload) > 5000
    fm_ref = _make_pdf_form(w_fan, fm_payload, form_res, compress=True)
    p_fan = w_fan.add_blank_page(width=500, height=500)
    p_fan[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
            NameObject("/XObject"): DictionaryObject({NameObject("/Fm1"): fm_ref}),
        }
    )
    c_fan = DecodedStreamObject()
    c_fan.set_data(b"/Fm1 Do\n" * 200)
    p_fan[NameObject("/Contents")] = w_fan._add_object(c_fan)
    buf_fan = io.BytesIO()
    w_fan.write(buf_fan)
    assert len(buf_fan.getvalue()) < 10_000

    t0 = time.perf_counter()
    with pytest.raises(ParseError) as exc_fan:
        parse_bytes(buf_fan.getvalue(), kind="pdf", source_name="form_fanout.pdf")
    assert exc_fan.value.code == ErrorCode.FILE_TOO_LARGE
    assert time.perf_counter() - t0 < 0.5

    # 2. Exponential /Form DAG (depth 15 -> 2^15 = 32,768 leaf invocations) from a tiny PDF.
    w_dag = PdfWriter()
    dag_font = w_dag._add_object(_make_pdf_font())
    leaf_res = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): dag_font})}
    )
    cur_ref = _make_pdf_form(
        w_dag, b"BT /F1 12 Tf (exponential leaf text payload) Tj ET", leaf_res
    )
    for level in range(15):
        child_name = NameObject(f"/N{level}")
        node_res = DictionaryObject(
            {NameObject("/XObject"): DictionaryObject({child_name: cur_ref})}
        )
        cur_ref = _make_pdf_form(
            w_dag, f"/N{level} Do /N{level} Do".encode("ascii"), node_res
        )
    p_dag = w_dag.add_blank_page(width=500, height=500)
    p_dag[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Root"): cur_ref})}
    )
    c_dag = DecodedStreamObject()
    c_dag.set_data(b"/Root Do")
    p_dag[NameObject("/Contents")] = w_dag._add_object(c_dag)
    buf_dag = io.BytesIO()
    w_dag.write(buf_dag)
    assert len(buf_dag.getvalue()) < 10_000

    t1 = time.perf_counter()
    with pytest.raises(ParseError) as exc_dag:
        parse_bytes(buf_dag.getvalue(), kind="pdf", source_name="form_dag.pdf")
    assert exc_dag.value.code == ErrorCode.FILE_TOO_LARGE
    assert time.perf_counter() - t1 < 0.5

    # 3. Invoked /Form cycle (F1 -> F2 -> F1 via Do) fails closed immediately.
    w_cyc = PdfWriter()
    cyc_font = w_cyc._add_object(_make_pdf_font())
    f1 = DecodedStreamObject()
    f1[NameObject("/Type")] = NameObject("/XObject")
    f1[NameObject("/Subtype")] = NameObject("/Form")
    f1.set_data(b"/F2 Do")
    f1_ref = w_cyc._add_object(f1)
    f2 = DecodedStreamObject()
    f2[NameObject("/Type")] = NameObject("/XObject")
    f2[NameObject("/Subtype")] = NameObject("/Form")
    f2.set_data(b"/F1 Do")
    f2_ref = w_cyc._add_object(f2)
    f1[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): cyc_font}),
            NameObject("/XObject"): DictionaryObject({NameObject("/F2"): f2_ref}),
        }
    )
    f2[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): cyc_font}),
            NameObject("/XObject"): DictionaryObject({NameObject("/F1"): f1_ref}),
        }
    )
    p_cyc = w_cyc.add_blank_page(width=500, height=500)
    p_cyc[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/F1"): f1_ref})}
    )
    c_cyc = DecodedStreamObject()
    c_cyc.set_data(b"/F1 Do")
    p_cyc[NameObject("/Contents")] = w_cyc._add_object(c_cyc)
    buf_cyc = io.BytesIO()
    w_cyc.write(buf_cyc)
    with pytest.raises(ParseError) as exc_cyc:
        parse_bytes(buf_cyc.getvalue(), kind="pdf", source_name="form_cycle.pdf")
    assert exc_cyc.value.code == ErrorCode.FILE_TOO_LARGE

    # 4. Shared /Resources dict (Form's /Resources contains itself, no self-Do) still passes.
    w_shared_res = PdfWriter()
    sr_font = w_shared_res._add_object(_make_pdf_font())
    sr_form = DecodedStreamObject()
    sr_form[NameObject("/Type")] = NameObject("/XObject")
    sr_form[NameObject("/Subtype")] = NameObject("/Form")
    sr_form.set_data(b"BT /F1 12 Tf (shared resources ok) Tj ET")
    sr_form_ref = w_shared_res._add_object(sr_form)
    shared_res = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): sr_font}),
            NameObject("/XObject"): DictionaryObject({NameObject("/Fm1"): sr_form_ref}),
        }
    )
    shared_res_ref = w_shared_res._add_object(shared_res)
    sr_form[NameObject("/Resources")] = shared_res_ref
    p_sr = w_shared_res.add_blank_page(width=500, height=500)
    p_sr[NameObject("/Resources")] = shared_res_ref
    c_sr = DecodedStreamObject()
    c_sr.set_data(b"/Fm1 Do")
    p_sr[NameObject("/Contents")] = w_shared_res._add_object(c_sr)
    buf_sr = io.BytesIO()
    w_shared_res.write(buf_sr)
    doc_sr = parse_bytes(buf_sr.getvalue(), kind="pdf", source_name="shared_res.pdf")
    assert len(doc_sr.blocks) == 1
    assert "shared resources ok" in doc_sr.blocks[0].text

    # 5. Inherited /Resources from ancestor /Pages + hex-escaped /Fm#31 Do + split /Contents array.
    w_inh = PdfWriter()
    inh_font = w_inh._add_object(_make_pdf_font())
    inh_fres = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): inh_font})}
    )
    inh_fm = _make_pdf_form(w_inh, fm_payload, inh_fres, compress=True)
    p_inh = w_inh.add_blank_page(width=500, height=500)
    if NameObject("/Resources") in p_inh:
        del p_inh[NameObject("/Resources")]
    pages_root = w_inh._pages.get_object()
    assert isinstance(pages_root, DictionaryObject)
    pages_root[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): inh_font}),
            NameObject("/XObject"): DictionaryObject({NameObject("/Fm1"): inh_fm}),
        }
    )
    part1 = DecodedStreamObject()
    part1.set_data(b"/Fm#31 Do\n" * 199 + b"/Fm1")
    part2 = DecodedStreamObject()
    part2.set_data(b" Do")
    p_inh[NameObject("/Contents")] = ArrayObject(
        [w_inh._add_object(part1), w_inh._add_object(part2)]
    )
    buf_inh = io.BytesIO()
    w_inh.write(buf_inh)
    with pytest.raises(ParseError) as exc_inh:
        parse_bytes(buf_inh.getvalue(), kind="pdf", source_name="inherited_res.pdf")
    assert exc_inh.value.code == ErrorCode.FILE_TOO_LARGE

    # 6. Mid-page visitor_text cap: tiny /Contents + /ToUnicode CMap expanding 1B -> 80 chars.
    w_cmap = PdfWriter()
    cmap_stream = DecodedStreamObject()
    cmap_stream.set_data(
        (
            "/CIDInit /ProcSet findresource begin\n"
            "12 dict begin\n"
            "begincmap\n"
            "1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
            "1 beginbfchar\n"
            f"<41> <{'0041' * 80}>\n"
            "endbfchar\n"
            "endcmap\n"
            "end\nend\n"
        ).encode("ascii")
    )
    cmap_font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
            NameObject("/ToUnicode"): w_cmap._add_object(cmap_stream),
        }
    )
    p_cmap = w_cmap.add_blank_page(width=500, height=500)
    p_cmap[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): w_cmap._add_object(cmap_font)})}
    )
    # 7,000 'A' bytes (~7.5 KB stream, well below 512 KB stream budget) -> 560,000 chars > 524,288!
    c_cmap = DecodedStreamObject()
    c_cmap.set_data(b"BT /F1 12 Tf " + (b"(" + b"A" * 100 + b") Tj\n") * 70 + b"ET")
    p_cmap[NameObject("/Contents")] = w_cmap._add_object(c_cmap)
    buf_cmap = io.BytesIO()
    w_cmap.write(buf_cmap)
    assert len(buf_cmap.getvalue()) < 15_000

    with pytest.raises(ParseError) as exc_cmap:
        parse_bytes(buf_cmap.getvalue(), kind="pdf", source_name="cmap_amp.pdf")
    assert exc_cmap.value.code == ErrorCode.FILE_TOO_LARGE


def test_r3_pdf_xobject_depth_fails_closed_past_16_and_allows_leaf_at_16() -> None:
    def build_nested_forms_pdf(levels: int) -> bytes:
        writer = PdfWriter()
        font_ref = writer._add_object(_make_pdf_font())
        leaf_res = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        cur_ref = _make_pdf_form(writer, b"BT /F1 12 Tf (depth leaf ok) Tj ET", leaf_res)
        for idx in range(levels - 1):
            name = NameObject(f"/L{idx}")
            res = DictionaryObject({NameObject("/XObject"): DictionaryObject({name: cur_ref})})
            cur_ref = _make_pdf_form(writer, f"/L{idx} Do".encode("ascii"), res)
        page = writer.add_blank_page(width=500, height=500)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/XObject"): DictionaryObject({NameObject("/Top"): cur_ref})}
        )
        contents = DecodedStreamObject()
        contents.set_data(b"/Top Do")
        page[NameObject("/Contents")] = writer._add_object(contents)
        buf = io.BytesIO()
        writer.write(buf)
        return buf.getvalue()

    # Exact depth 16 (leaf Form at level 16 with only /Font resources) passes cleanly.
    doc16 = parse_bytes(build_nested_forms_pdf(16), kind="pdf", source_name="depth16.pdf")
    assert len(doc16.blocks) == 1
    assert "depth leaf ok" in doc16.blocks[0].text

    # Depth 17 (Form nested past _PDF_MAX_XOBJECT_DEPTH=16) fails closed immediately.
    t0 = time.perf_counter()
    with pytest.raises(ParseError) as exc17:
        parse_bytes(build_nested_forms_pdf(17), kind="pdf", source_name="depth17.pdf")
    assert exc17.value.code == ErrorCode.FILE_TOO_LARGE
    assert time.perf_counter() - t0 < 0.5


# ---------------------------------------------------------------------------
# Wave 4B R-4: EPUB font-obfuscation suffix exemption bypass
# ---------------------------------------------------------------------------


def test_r4_epub_rejects_encrypted_xhtml_with_font_suffix_and_allows_obfuscated_font() -> None:
    container_xml = (
        '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>'
    )
    for alg in (
        "http://www.idpf.org/2008/embedding",
        "http://ns.adobe.com/pdf/enc#RC",
    ):
        # 1. Encrypted XHTML chapter disguised with .woff2 suffix MUST fail with ENCRYPTED_DOCUMENT.
        disguised_opf = (
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            "<manifest>"
            '<item id="ch1" href="text/ch1.woff2" media-type="application/xhtml+xml"/>'
            "</manifest>"
            '<spine><itemref idref="ch1"/></spine></package>'
        )
        disguised_enc = f"""<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
            xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
          <enc:EncryptedData>
            <enc:EncryptionMethod Algorithm="{alg}"/>
            <enc:CipherData><enc:CipherReference URI="OEBPS/text/ch1.woff2"/></enc:CipherData>
          </enc:EncryptedData>
        </encryption>"""
        disguised_epub = _build_epub_custom(
            {
                "META-INF/container.xml": container_xml,
                "META-INF/encryption.xml": disguised_enc,
                "OEBPS/content.opf": disguised_opf,
                "OEBPS/text/ch1.woff2": "<html><body><p>Secret DRM chapter</p></body></html>",
            }
        )
        with pytest.raises(ParseError) as exc:
            parse_bytes(disguised_epub, kind="epub")
        assert exc.value.code == ErrorCode.ENCRYPTED_DOCUMENT, alg

        # 2. Legitimate obfuscated font (never read as HTML/OPF/Nav/NCX) still parses cleanly.
        legit_opf = (
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            "<manifest>"
            '<item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="f1" href="fonts/body.woff2" media-type="font/woff2"/>'
            "</manifest>"
            '<spine><itemref idref="ch1"/></spine></package>'
        )
        legit_enc = f"""<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
            xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
          <enc:EncryptedData>
            <enc:EncryptionMethod Algorithm="{alg}"/>
            <enc:CipherData><enc:CipherReference URI="OEBPS/fonts/body.woff2"/></enc:CipherData>
          </enc:EncryptedData>
        </encryption>"""
        legit_epub = _build_epub_custom(
            {
                "META-INF/container.xml": container_xml,
                "META-INF/encryption.xml": legit_enc,
                "OEBPS/content.opf": legit_opf,
                "OEBPS/text/ch1.xhtml": "<html><body><p>Readable chapter</p></body></html>",
                "OEBPS/fonts/body.woff2": b"wOF2obfuscated",
            }
        )
        doc = parse_bytes(legit_epub, kind="epub")
        assert [b.text for b in doc.blocks] == ["Readable chapter"]


def test_w4c_pdf_noop_form_dag_and_sub_floor_fanout_fail_fast() -> None:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    # 1. Exact 4-level no-op Form DAG (4 * 6^4 = 5,184 leaf invocations) fails fast.
    writer = PdfWriter()
    leaf_ref = _make_pdf_form(writer, b"q Q\n", DictionaryObject(), compress=True)
    prev_ref = leaf_ref
    for level in range(4):
        child_name = f"/C{level}"
        body = (f"{child_name} Do\n" * 6).encode("ascii")
        res = DictionaryObject(
            {NameObject("/XObject"): DictionaryObject({NameObject(child_name): prev_ref})}
        )
        prev_ref = _make_pdf_form(writer, body, res, compress=True)
    page = writer.add_blank_page(width=500, height=500)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Top"): prev_ref})}
    )
    contents = DecodedStreamObject()
    contents.set_data(b"/Top Do\n" * 4)
    page[NameObject("/Contents")] = writer._add_object(contents)
    buf = io.BytesIO()
    writer.write(buf)
    t0 = time.perf_counter()
    with pytest.raises(ParseError) as exc:
        parse_bytes(buf.getvalue(), kind="pdf", source_name="noop_dag.pdf")
    assert exc.value.code == ErrorCode.FILE_TOO_LARGE
    assert time.perf_counter() - t0 < 0.5

    # 2. 1 KB PDF invoking a 17.4 KB FlateDecode no-op Form 30 times (~522 KB) fails fast.
    w2 = PdfWriter()
    font_ref = w2._add_object(_make_pdf_font())
    fres = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})
    fm_ref = _make_pdf_form(w2, b"q Q\n" * 4350, fres, compress=True)
    p2 = w2.add_blank_page(width=500, height=500)
    p2[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/L"): fm_ref})}
    )
    c2 = DecodedStreamObject()
    c2.set_data(b"/L Do\n" * 30)
    p2[NameObject("/Contents")] = w2._add_object(c2)
    buf2 = io.BytesIO()
    w2.write(buf2)
    t1 = time.perf_counter()
    with pytest.raises(ParseError) as exc2:
        parse_bytes(buf2.getvalue(), kind="pdf", source_name="sub_floor_fanout.pdf")
    assert exc2.value.code == ErrorCode.FILE_TOO_LARGE
    assert time.perf_counter() - t1 < 0.5
