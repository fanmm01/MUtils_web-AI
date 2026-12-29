"""Comprehensive tests for EPUB, CHM (ITSF + LZX), MHTML, RTF, and RST parsers."""

from __future__ import annotations

import base64
import io
import struct
import zipfile
from pathlib import Path

import pytest

from docloc import (
    Chunker,
    ChunkOptions,
    ErrorCode,
    LocatorKind,
    ParseError,
    ParseOptions,
    ParserRegistry,
    build_reading_projection,
    extract_context_window,
    parse_and_chunk,
    parse_bytes,
    verify_locator,
)


def _encode_encint(value: int) -> bytes:
    if value == 0:
        return b"\x00"
    parts: list[int] = []
    v = value
    while v > 0:
        parts.append(v & 0x7F)
        v >>= 7
    parts.reverse()
    out = bytearray()
    for i, part in enumerate(parts):
        out.append(part | (0x80 if i < len(parts) - 1 else 0))
    return bytes(out)


class _LzxBitWriter:
    """16-bit little-endian MSB-first bitstream writer matching MS-LZX."""

    def __init__(self) -> None:
        self._out = bytearray()
        self._word = 0
        self._bits = 0

    def write(self, value: int, count: int) -> None:
        for shift in range(count - 1, -1, -1):
            bit = (value >> shift) & 1
            self._word = (self._word << 1) | bit
            self._bits += 1
            if self._bits == 16:
                self._out.extend(struct.pack("<H", self._word))
                self._word = 0
                self._bits = 0

    def align(self) -> None:
        if self._bits > 0:
            self._word <<= 16 - self._bits
            self._out.extend(struct.pack("<H", self._word))
            self._word = 0
            self._bits = 0

    def write_raw(self, raw: bytes) -> None:
        self.align()
        self._out.extend(raw)

    def to_bytes(self) -> bytes:
        self.align()
        return bytes(self._out)


def _canonical_codes(lengths: list[int], max_bits: int = 16) -> dict[int, tuple[int, int]]:
    counts = [0] * (max_bits + 1)
    for length in lengths:
        if length > 0:
            counts[length] += 1
    code = 0
    next_code = [0] * (max_bits + 1)
    for bits in range(1, max_bits + 1):
        code = (code + counts[bits - 1]) << 1
        next_code[bits] = code
    result: dict[int, tuple[int, int]] = {}
    for sym, length in enumerate(lengths):
        if length > 0:
            result[sym] = (next_code[length], length)
            next_code[length] += 1
    return result


def _write_lzx_tree_lengths(writer: _LzxBitWriter, lens: list[int]) -> None:
    """Encode code lengths using a minimal PreTree (symbols 0..16, 17, 18)."""
    # Fixed 5-bit PreTree for symbols 0..19 (each length = 5 -> 20*5 <= 32, valid canonical tree).
    pre_lens = [5] * 20
    pre_codes = _canonical_codes(pre_lens, max_bits=16)
    for length in pre_lens:
        writer.write(length, 4)

    pos = 0
    n = len(lens)
    while pos < n:
        if lens[pos] == 0:
            run = 0
            while pos + run < n and lens[pos + run] == 0:
                run += 1
            while run >= 20:
                chunk = min(run, 51)
                code, bits = pre_codes[18]
                writer.write(code, bits)
                writer.write(chunk - 20, 5)
                pos += chunk
                run -= chunk
            while run >= 4:
                chunk = min(run, 19)
                code, bits = pre_codes[17]
                writer.write(code, bits)
                writer.write(chunk - 4, 4)
                pos += chunk
                run -= chunk
            for _ in range(run):
                code, bits = pre_codes[0]
                writer.write(code, bits)
                pos += 1
        else:
            # Delta from initial 0: (0 - z) % 17 == lens[pos] -> z = (17 - lens[pos]) % 17
            z = (17 - lens[pos]) % 17
            code, bits = pre_codes[z]
            writer.write(code, bits)
            pos += 1


def _build_lzx_uncompressed_stream(payload: bytes) -> bytes:
    """Build a valid MS-LZX Type 3 (Uncompressed) stream."""
    writer = _LzxBitWriter()
    writer.write(0, 1)  # e8_flag = 0
    writer.write(3, 3)  # block_type = 3 (Uncompressed)
    writer.write(len(payload), 24)
    writer.align()
    writer.write_raw(struct.pack("<III", 1, 1, 1))
    writer.write_raw(payload)
    if len(payload) & 1:
        writer.write_raw(b"\x00")
    return writer.to_bytes()


def _build_lzx_verbatim_stream(literal_prefix: bytes, match_len: int, match_offset: int) -> bytes:
    """Build an MS-LZX Type 1 (Verbatim) stream with literals followed by a match."""
    # Window bits=15 -> 30 position slots -> main_elements = 256 + 240 = 496.
    # Assign 8-bit codes to all 256 literals? Wait: we also need 1 match symbol!
    # So use only the distinct literal bytes + 1 match symbol with short canonical code lengths.
    unique_lits = sorted(set(literal_prefix))
    # For match_offset >= 3 (not R0/R1/R2), formatted_offset = match_offset + 2.
    # Locate the matching slot and extra bits within the 30-slot window table.
    formatted = match_offset + 2
    slot = 0
    extra_bits = 0
    extra_val = 0
    acc = 0
    for s in range(30):
        eb = 0 if s < 4 else (s // 2) - 1
        span = 1 << eb
        if acc <= formatted < acc + span:
            slot = s
            extra_bits = eb
            extra_val = formatted - acc
            break
        acc += span

    assert 2 <= match_len <= 8
    match_sym = 256 + (slot << 3) + (match_len - 2)
    used_syms = [*unique_lits, match_sym]
    # Pick uniform bit-length k such that 2**k >= len(used_syms).
    k = max(1, (len(used_syms) - 1).bit_length())
    main_lens = [0] * (256 + 30 * 8)
    for sym in used_syms:
        main_lens[sym] = k
    main_codes = _canonical_codes(main_lens)
    len_lens = [0] * 249
    len_lens[0] = 1

    total_out = len(literal_prefix) + match_len
    writer = _LzxBitWriter()
    writer.write(0, 1)  # e8_flag = 0
    writer.write(1, 3)  # block_type = 1 (Verbatim)
    writer.write(total_out, 24)
    _write_lzx_tree_lengths(writer, main_lens[:256])
    _write_lzx_tree_lengths(writer, main_lens[256:])
    _write_lzx_tree_lengths(writer, len_lens)

    for b in literal_prefix:
        code, bits = main_codes[b]
        writer.write(code, bits)
    code, bits = main_codes[match_sym]
    writer.write(code, bits)
    if extra_bits > 0:
        writer.write(extra_val, extra_bits)
    return writer.to_bytes()


def _build_chm_bytes(
    sec0_files: dict[str, bytes],
    sec1_files: dict[str, bytes] | None = None,
    *,
    lzx_stream: bytes | None = None,
    uncompressed_len: int | None = None,
    transform_guid: str | None = "{7FC28940-9D31-11D0-9B27-00A0C91E9C7C}",
    lcid: int = 0x0409,
    itsp_lcid: int | None = None,
    reset_interval_units: int = 2,
    reset_offsets: list[int] | None = None,
    itsf_header_len: int = 96,
    raw_name_encoding: str = "utf-8",
    extra_sec1_span: tuple[str, int, int] | None = None,
) -> bytes:
    """Build a spec-compliant ITSF v3 CHM binary archive in memory."""
    sec0 = dict(sec0_files)
    entries: list[tuple[str, int, int, int]] = []

    if sec1_files or extra_sec1_span is not None:
        sec1_buf = bytearray()
        for name, content in (sec1_files or {}).items():
            entries.append((name, 1, len(sec1_buf), len(content)))
            sec1_buf.extend(content)
        if extra_sec1_span is not None:
            entries.append((extra_sec1_span[0], 1, extra_sec1_span[1], extra_sec1_span[2]))
        raw_sec1 = bytes(sec1_buf)
        comp = lzx_stream if lzx_stream is not None else _build_lzx_uncompressed_stream(raw_sec1)
        uncomp_total = uncompressed_len if uncompressed_len is not None else len(raw_sec1)

        ctrl = (
            struct.pack("<I4sIIII", 6, b"LZXC", 2, reset_interval_units, 1, 0)
            + b"\x00\x00\x00\x00"
        )
        rt_offs = reset_offsets if reset_offsets is not None else [0]
        rt = struct.pack("<IIIIQQQ", 2, len(rt_offs), 8, 40, uncomp_total, len(comp), 0x8000) + (
            struct.pack(f"<{len(rt_offs)}Q", *rt_offs)
        )
        sec0["::DataSpace/Storage/MSCompressed/ControlData"] = ctrl
        sec0["::DataSpace/Storage/MSCompressed/Content"] = comp
        sec0[
            "::DataSpace/Storage/MSCompressed/Transform/"
            "{7FC28940-9D31-11D0-9B27-00A0C91E9C7C}/InstanceData/ResetTable"
        ] = rt
        if transform_guid is not None:
            sec0["::DataSpace/Storage/MSCompressed/Transform/List"] = transform_guid.encode(
                "utf-16-le"
            )

    sec0_buf = bytearray()
    for name, content in sec0.items():
        entries.append((name, 0, len(sec0_buf), len(content)))
        sec0_buf.extend(content)

    # Build PMGL listing chunk
    chunk_size = 4096
    pmgl_body = bytearray()
    for name, section, offset, length in sorted(entries, key=lambda item: item[0].lower()):
        name_bytes = name.encode(raw_name_encoding)
        pmgl_body.extend(_encode_encint(len(name_bytes)))
        pmgl_body.extend(name_bytes)
        pmgl_body.extend(_encode_encint(section))
        pmgl_body.extend(_encode_encint(offset))
        pmgl_body.extend(_encode_encint(length))

    assert len(pmgl_body) + 20 <= chunk_size
    free_space = chunk_size - 20 - len(pmgl_body)
    pmgl_chunk = (
        struct.pack("<4sIIii", b"PMGL", free_space, 0, -1, -1)
        + bytes(pmgl_body)
        + (b"\x00" * free_space)
    )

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
        0,
        -1,
        1,
        itsp_lcid if itsp_lcid is not None else lcid,
    ) + (b"\x00" * (84 - 52))
    dir_bytes = itsp_header + pmgl_chunk

    header_len = 96
    sec0_table_off = header_len
    sec0_table_len = 24
    dir_off = sec0_table_off + sec0_table_len
    dir_len = len(dir_bytes)
    content_off = dir_off + dir_len

    itsf_header = (
        struct.pack("<4sIIIII", b"ITSF", 3, itsf_header_len, 1, 0, lcid)
        + (b"\x00" * 32)
        + struct.pack("<QQQQQ", sec0_table_off, sec0_table_len, dir_off, dir_len, content_off)
    )
    assert len(itsf_header) == header_len
    return itsf_header + (b"\x00" * sec0_table_len) + dir_bytes + bytes(sec0_buf)


def _build_epub_bytes(
    *,
    epub3: bool = True,
    encryption_xml: str | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>""",
        )
        if encryption_xml is not None:
            zf.writestr("META-INF/encryption.xml", encryption_xml)

        nav_manifest = (
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            if epub3
            else '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        )
        spine_attr = "" if epub3 else ' toc="ncx"'
        zf.writestr(
            "OEBPS/content.opf",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="{'3.0' if epub3 else '2.0'}">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>分布式手册</dc:title>
  </metadata>
  <manifest>
    {nav_manifest}
    <item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="ch2" href="text/ch2.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine{spine_attr}>
    <itemref idref="ch1"/>
    <itemref idref="ch2"/>
  </spine>
</package>""",
        )
        if epub3:
            zf.writestr(
                "OEBPS/nav.xhtml",
                """<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<body><nav epub:type="toc"><ol>
  <li><a href="text/ch1.xhtml">第一章 概览</a></li>
  <li><a href="text/ch2.xhtml">第二章 参数表</a></li>
</ol></nav></body></html>""",
            )
        else:
            zf.writestr(
                "OEBPS/toc.ncx",
                """<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">
  <navMap>
    <navPoint id="p1" playOrder="1">
      <navLabel><text>第一章 概览</text></navLabel>
      <content src="text/ch1.xhtml"/>
    </navPoint>
    <navPoint id="p2" playOrder="2">
      <navLabel><text>第二章 参数表</text></navLabel>
      <content src="text/ch2.xhtml"/>
    </navPoint>
  </navMap>
</ncx>""",
            )
        zf.writestr(
            "OEBPS/text/ch1.xhtml",
            """<html xmlns="http://www.w3.org/1999/xhtml">
<body>
  <p>共享段落内容。</p>
  <p>错误码 <code>ERR</code>-<span>404</span> 需核对节点。</p>
</body></html>""",
        )
        zf.writestr(
            "OEBPS/text/ch2.xhtml",
            """<html xmlns="http://www.w3.org/1999/xhtml">
<body>
  <p>共享段落内容。</p>
  <table>
    <tr><th>参数</th><th>默认值</th></tr>
    <tr><td>timeout</td><td>30s</td></tr>
    <tr><td>retry</td><td>3</td></tr>
  </table>
</body></html>""",
        )
    return buf.getvalue()


def test_registry_advertises_all_19_extensions_available() -> None:
    caps = {cap.kind: cap for cap in ParserRegistry().capabilities()}
    expected = {
        "md",
        "markdown",
        "txt",
        "rst",
        "docx",
        "doc",
        "rtf",
        "xlsx",
        "xls",
        "csv",
        "tsv",
        "pptx",
        "html",
        "htm",
        "mht",
        "mhtml",
        "epub",
        "chm",
        "pdf",
    }
    assert set(caps) == expected
    assert all(cap.available for cap in caps.values()), caps


@pytest.mark.parametrize("epub3", [True, False])
def test_epub_chapters_tables_provenance_and_cross_chapter_isolation(
    tmp_path: Path, epub3: bool
) -> None:
    epub_path = tmp_path / ("book_v3.epub" if epub3 else "book_v2.epub")
    epub_path.write_bytes(_build_epub_bytes(epub3=epub3))

    doc, chunks = parse_and_chunk(epub_path, target_tokens=100, overlap_tokens=10, table_mode="row")
    assert doc.format == "epub"
    assert any("分布式手册" in d for d in doc.diagnostics)

    kinds = [b.locator.kind for b in doc.blocks]
    assert LocatorKind.EPUB_SECTION in kinds
    assert LocatorKind.EPUB_TABLE in kinds
    assert any("ERR-404" in b.text and b.locator.page == 1 for b in doc.blocks)

    table_chunks = [c for c in chunks if c.locator.kind == LocatorKind.EPUB_TABLE]
    assert len(table_chunks) == 2
    assert table_chunks[0].locator.format_label() == "Ch.2 Table 1"
    assert table_chunks[0].text == "参数\t默认值\ntimeout\t30s"
    assert table_chunks[1].text == "参数\t默认值\nretry\t3"

    for chunk in chunks:
        verify_locator(chunk, doc)

    # Identical paragraph in Ch.1 and Ch.2 must stay isolated to its own chapter in preview.
    projection = build_reading_projection(doc)
    shared_ch1 = next(c for c in chunks if c.text == "共享段落内容。" and c.locator.page == 1)
    shared_ch2 = next(c for c in chunks if c.text == "共享段落内容。" and c.locator.page == 2)
    ctx1 = extract_context_window(projection, shared_ch1, before=0, after=0)
    ctx2 = extract_context_window(projection, shared_ch2, before=0, after=0)
    assert ctx1.status == "mapped"
    assert ctx2.status == "mapped"
    assert ctx1.cited_ranges != ctx2.cited_ranges


def test_epub_drm_vs_font_obfuscation_and_zip_bomb() -> None:
    # Font obfuscation is harmless and must still parse.
    font_enc = """<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
      xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
      <enc:EncryptedData>
        <enc:EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>
        <enc:CipherData><enc:CipherReference URI="OEBPS/fonts/body.otf"/></enc:CipherData>
      </enc:EncryptedData>
    </encryption>"""
    doc = parse_bytes(_build_epub_bytes(encryption_xml=font_enc), kind="epub")
    assert doc.blocks

    # DRM-encrypted chapter must fail honestly with ENCRYPTED_DOCUMENT.
    drm_enc = """<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
      xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
      <enc:EncryptedData>
        <enc:EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>
        <enc:CipherData><enc:CipherReference URI="OEBPS/text/ch1.xhtml"/></enc:CipherData>
      </enc:EncryptedData>
    </encryption>"""
    with pytest.raises(ParseError) as exc:
        parse_bytes(_build_epub_bytes(encryption_xml=drm_enc), kind="epub")
    assert exc.value.code == ErrorCode.ENCRYPTED_DOCUMENT

    # Corrupt archive -> CORRUPT_DOCUMENT.
    with pytest.raises(ParseError) as corrupt_exc:
        parse_bytes(b"not a zip", kind="epub")
    assert corrupt_exc.value.code == ErrorCode.CORRUPT_DOCUMENT

    # High-ratio compressed member -> FILE_TOO_LARGE.
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="c.opf"/></rootfiles></container>',
        )
        zf.writestr(
            "c.opf",
            '<package><manifest><item id="a" href="a.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="a"/></spine></package>',
        )
        zf.writestr("a.xhtml", "<html><body><p>" + ("A" * 65536) + "</p></body></html>")
    bomb_bytes = bomb_buf.getvalue()
    with pytest.raises(ParseError) as bomb_exc:
        parse_bytes(bomb_bytes, kind="epub", options=ParseOptions(max_bytes=len(bomb_bytes) + 64))
    assert bomb_exc.value.code == ErrorCode.FILE_TOO_LARGE


def test_chm_section0_and_hhc_ordering_with_table_chunking() -> None:
    hhc = """<html><body><ul>
      <li><object type="text/sitemap">
        <param name="Name" value="快速开始">
        <param name="Local" value="docs/start.htm">
      </object></li>
      <li><object type="text/sitemap">
        <param name="Name" value="命令表">
        <param name="Local" value="docs/cmd.htm">
      </object></li>
    </ul></body></html>""".encode("gb18030")
    t1 = (
        '<html><head><meta charset="gb18030"></head><body>'
        "<p>共享提示文本。</p><p>初始化模块 <code>INIT-01</code>。</p></body></html>"
    ).encode("gb18030")
    t2 = (
        "<html><body><p>共享提示文本。</p>"
        "<table><tr><th>命令</th><th>说明</th></tr>"
        "<tr><td>start</td><td>启动服务</td></tr>"
        "<tr><td>stop</td><td>停止服务</td></tr></table></body></html>"
    ).encode()

    chm_data = _build_chm_bytes(
        {
            "/toc.hhc": hhc,
            "/docs/cmd.htm": t2,
            "/docs/start.htm": t1,
        },
        lcid=0x0804,
    )
    doc = parse_bytes(chm_data, kind="chm", source_name="help.chm")
    assert doc.format == "chm"
    # .hhc ordering places start.htm (Topic 1) before cmd.htm (Topic 2).
    topic1_blocks = [b for b in doc.blocks if b.locator.page == 1]
    topic2_blocks = [b for b in doc.blocks if b.locator.page == 2]
    assert any("INIT-01" in b.text for b in topic1_blocks)
    assert topic1_blocks[0].heading == "快速开始"
    assert any(b.locator.kind == LocatorKind.HELP_TABLE for b in topic2_blocks)

    chunks = Chunker().split(
        doc, ChunkOptions(target_tokens=80, overlap_tokens=10, table_mode="row")
    )
    for chunk in chunks:
        verify_locator(chunk, doc)

    table_chunks = [c for c in chunks if c.locator.kind == LocatorKind.HELP_TABLE]
    assert len(table_chunks) == 2
    assert table_chunks[0].locator.format_label() == "Topic 2 Table 1"
    assert table_chunks[1].text == "命令\t说明\nstop\t停止服务"

    # Cross-topic preview isolation.
    proj = build_reading_projection(doc)
    c1 = next(c for c in chunks if c.text == "共享提示文本。" and c.locator.page == 1)
    c2 = next(c for c in chunks if c.text == "共享提示文本。" and c.locator.page == 2)
    w1 = extract_context_window(proj, c1, before=0, after=0)
    w2 = extract_context_window(proj, c2, before=0, after=0)
    assert w1.status == "mapped" and w2.status == "mapped"
    assert w1.cited_ranges != w2.cited_ranges


def test_chm_section1_lzx_uncompressed_and_verbatim_huffman_decompression() -> None:
    # 1. Section 1 with LZX Type 3 (Uncompressed) block.
    html_body = "<html><body><h1>LZX 帮助</h1><p>压缩正文 ERR-500。</p></body></html>".encode()
    chm_uncomp = _build_chm_bytes({}, sec1_files={"/index.htm": html_body})
    doc1 = parse_bytes(chm_uncomp, kind="chm")
    assert any("ERR-500" in b.text for b in doc1.blocks)

    # 2. Section 1 with LZX Type 1 (Verbatim Huffman + LZ77 match).
    # Prefix: b"<p>ABCD" (7 bytes) + match_len=4, match_offset=4 -> "ABCD"
    # Final uncompressed HTML: b"<p>ABCDABCD" -> text "ABCDABCD"
    prefix = b"<p>ABCD"
    lzx_v1 = _build_lzx_verbatim_stream(prefix, match_len=4, match_offset=4)
    expected_html = b"<p>ABCDABCD"
    chm_v1 = _build_chm_bytes(
        {},
        sec1_files={"/verbatim.htm": expected_html},
        lzx_stream=lzx_v1,
        uncompressed_len=len(expected_html),
    )
    doc2 = parse_bytes(chm_v1, kind="chm")
    assert [b.text for b in doc2.blocks] == ["ABCDABCD"]


def test_chm_honest_failure_modes() -> None:
    with pytest.raises(ParseError) as bad_magic:
        parse_bytes(b"NOT_A_CHM_FILE", kind="chm")
    assert bad_magic.value.code == ErrorCode.CORRUPT_DOCUMENT

    # Unsupported transform GUID
    bad_transform = _build_chm_bytes(
        {},
        sec1_files={"/a.htm": b"<p>hi</p>"},
        transform_guid="{00000000-0000-0000-0000-000000000000}",
    )
    with pytest.raises(ParseError) as unsup:
        parse_bytes(bad_transform, kind="chm")
    assert unsup.value.code == ErrorCode.UNSUPPORTED_FORMAT


def test_mhtml_rtf_and_rst_parsers() -> None:
    # 1. MHTML (multipart/related with base64 HTML + Subject fallback)
    html_part = (
        "<html><body><h1>离线帮助</h1>"
        "<table><tr><th>项</th><th>值</th></tr><tr><td>模式</td><td>离线</td></tr></table>"
        "</body></html>"
    ).encode()
    b64 = base64.b64encode(html_part).decode("ascii")
    mhtml = (
        "MIME-Version: 1.0\r\n"
        "Subject: Help Snapshot\r\n"
        'Content-Type: multipart/related; boundary="BOUND"; start="<root>"\r\n\r\n'
        "--BOUND\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        "Content-Transfer-Encoding: base64\r\n"
        "Content-ID: <root>\r\n\r\n"
        f"{b64}\r\n"
        "--BOUND--\r\n"
    ).encode()
    mht_doc = parse_bytes(mhtml, kind="mht")
    assert mht_doc.format == "mht"
    assert any(b.locator.kind == LocatorKind.HTML_TABLE for b in mht_doc.blocks)
    mht_chunks = Chunker().split(mht_doc, ChunkOptions(target_tokens=80, overlap_tokens=10))
    for chunk in mht_chunks:
        verify_locator(chunk, mht_doc)

    with pytest.raises(ParseError) as bad_mht:
        parse_bytes(b"plain non-mime bytes", kind="mhtml")
    assert bad_mht.value.code == ErrorCode.CORRUPT_DOCUMENT

    # 2. RTF
    rtf_bytes = rb"{\rtf1\ansi First paragraph.\par Second paragraph ERR-200.\par}"
    rtf_doc = parse_bytes(rtf_bytes, kind="rtf")
    assert rtf_doc.format == "rtf"
    assert [b.text for b in rtf_doc.blocks] == ["First paragraph.", "Second paragraph ERR-200."]
    assert rtf_doc.blocks[0].locator.kind == LocatorKind.WORD_PARAGRAPH

    with pytest.raises(ParseError) as bad_rtf:
        parse_bytes(b"not rtf", kind="rtf")
    assert bad_rtf.value.code == ErrorCode.CORRUPT_DOCUMENT

    # 3. RST (with overline heading, underline heading, and code-block adornment protection)
    rst_text = (
        "==========\n"
        "系统帮助\n"
        "==========\n\n"
        "简介说明。\n\n"
        "配置示例\n"
        "--------\n\n"
        ".. code-block:: text\n\n"
        "   假标题\n"
        "   ======\n\n"
        "恢复正文。\n"
    ).encode()
    rst_doc = parse_bytes(rst_text, kind="rst")
    assert rst_doc.format == "rst"
    assert rst_doc.reading_text != ""
    assert any(b.heading == "系统帮助" and "简介说明" in b.text for b in rst_doc.blocks)
    assert any(b.heading == "配置示例" and "假标题" in b.text for b in rst_doc.blocks)
    # "假标题" inside code-block must NOT overwrite heading!
    last_block = rst_doc.blocks[-1]
    assert last_block.text == "恢复正文。"
    assert last_block.heading == "配置示例"
    rst_chunks = Chunker().split(rst_doc, ChunkOptions(target_tokens=100, overlap_tokens=10))
    for chunk in rst_chunks:
        verify_locator(chunk, rst_doc)
    proj = build_reading_projection(rst_doc)
    ctx = extract_context_window(proj, rst_chunks[-1], before=1, after=0)
    assert ctx.status == "mapped"


def test_review_regressions_chm_lzx_and_quirks() -> None:
    from docloc.parsers.chm import _LzxDecompressor

    # P0-1: 38-byte truncated Microsoft hhc.exe Transform/List GUID prefix must succeed.
    html = b"<html><head><title>Real Topic Title</title></head><body><p>OK</p></body></html>"
    chm_38 = _build_chm_bytes(
        {},
        sec1_files={"/007943b8.htm": html},
        transform_guid="{7FC28940-9D31-11D0",
    )
    doc = parse_bytes(chm_38, kind="chm")
    assert [b.text for b in doc.blocks] == ["OK"]
    # P2-2: Real HTML <title> wins over generic filename fallback when no .hhc title exists.
    assert doc.blocks[0].heading == "Real Topic Title"

    # P0-3: Malformed LZX match exceeding block_remaining fails fast (no infinite loop).
    bad_writer = _LzxBitWriter()
    bad_writer.write(0, 1)  # e8_flag = 0
    bad_writer.write(1, 3)  # Verbatim
    bad_writer.write(2, 24)  # block_remaining = 2
    main_lens = [0] * (256 + 30 * 8)
    main_lens[ord("A")] = 1
    match_sym = 256 + (0 << 3) + (5 - 2)  # slot 0 (R0=1), length 5 > remaining 1
    main_lens[match_sym] = 1
    main_codes = _canonical_codes(main_lens)
    len_lens = [0] * 249
    len_lens[0] = 1
    _write_lzx_tree_lengths(bad_writer, main_lens[:256])
    _write_lzx_tree_lengths(bad_writer, main_lens[256:])
    _write_lzx_tree_lengths(bad_writer, len_lens)
    bad_writer.write(*main_codes[ord("A")])
    bad_writer.write(*main_codes[match_sym])
    dec_bad = _LzxDecompressor(bad_writer.to_bytes(), window_bits=15, reset_interval=0)
    with pytest.raises(ParseError) as overflow_exc:
        dec_bad.decompress(10)
    assert overflow_exc.value.code == ErrorCode.CORRUPT_DOCUMENT

    # P1-1: Type 3 uncompressed odd-length block split across 32 KiB frame boundary.
    w = _LzxBitWriter()
    w.write(0, 1)  # e8_flag = 0
    # Block 1: length 32767 (odd -> 1 pad byte)
    w.write(3, 3)
    w.write(32767, 24)
    w.align()
    w.write_raw(struct.pack("<III", 1, 1, 1))
    w.write_raw(b"A" * 32767 + b"\x00")
    # Block 2: length 3 (odd -> 1 byte in frame 0, 2 bytes in frame 1 -> still needs 1 pad byte!)
    w.write(3, 3)
    w.write(3, 24)
    w.align()
    w.write_raw(struct.pack("<III", 1, 1, 1))
    w.write_raw(b"BBB\x00")
    # Block 3: length 2 ("CC")
    w.write(3, 3)
    w.write(2, 24)
    w.align()
    w.write_raw(struct.pack("<III", 1, 1, 1))
    w.write_raw(b"CC")
    dec_split = _LzxDecompressor(w.to_bytes(), window_bits=15, reset_interval=0)
    out = dec_split.decompress(32772)
    assert out == (b"A" * 32767) + b"BBBCC"

    # P1-2: intel_filesize >= 0x80000000 treated as signed negative (no struct.error crash).
    e8_payload = b"\xe8" + struct.pack("<i", -1) + (b"Z" * 16)
    e8_writer = _LzxBitWriter()
    e8_writer.write(1, 1)  # e8_flag = 1
    e8_writer.write(0x8000, 16)
    e8_writer.write(0x0001, 16)
    e8_writer.write(3, 3)
    e8_writer.write(len(e8_payload), 24)
    e8_writer.align()
    e8_writer.write_raw(struct.pack("<III", 1, 1, 1))
    e8_writer.write_raw(e8_payload + (b"\x00" if len(e8_payload) & 1 else b""))
    dec_e8 = _LzxDecompressor(e8_writer.to_bytes(), window_bits=15, reset_interval=0)
    assert dec_e8.decompress(len(e8_payload)) == e8_payload


def test_review_regressions_epub_html_mhtml_and_rst() -> None:
    # P1-3: Corrupt EPUB member CRC-32 must raise ParseError(CORRUPT_DOCUMENT), not BadZipFile.
    raw_epub = bytearray(_build_epub_bytes(epub3=True))
    marker = b"OEBPS/text/ch1.xhtml"
    idx = raw_epub.find(marker)
    assert idx != -1
    # Flip a byte inside the compressed stream right after the local header filename.
    corrupt_pos = idx + len(marker) + 4
    raw_epub[corrupt_pos] ^= 0xFF
    with pytest.raises(ParseError) as crc_exc:
        parse_bytes(bytes(raw_epub), kind="epub")
    assert crc_exc.value.code == ErrorCode.CORRUPT_DOCUMENT

    # P1-4: Deeply nested HTML (1200 levels) must not raise RecursionError.
    deep_html = (b"<div>" * 1200) + b"<p>Deep OK</p>" + (b"</div>" * 1200)
    deep_doc = parse_bytes(deep_html, kind="html")
    assert [b.text for b in deep_doc.blocks] == ["Deep OK"]

    # P2-2: EPUB chapter <title> wins over generic "Chapter N" fallback when no TOC/book title.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="c.opf"/></rootfiles></container>',
        )
        zf.writestr(
            "c.opf",
            '<package><manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr(
            "c1.xhtml",
            "<html><head><title>Real Chapter Title</title></head><body><p>Body</p></body></html>",
        )
    ep = parse_bytes(buf.getvalue(), kind="epub")
    assert ep.blocks[0].heading == "Real Chapter Title"

    # P2-3: RST indented "::" does not swallow siblings, and tab-indented code-block works.
    rst_sub = parse_bytes(b"  - Subitem::\n\n      code_line()\n\n  - Next subitem\n", kind="rst")
    assert [b.text for b in rst_sub.blocks] == [
        "  - Subitem::",
        "      code_line()",
        "  - Next subitem",
    ]
    rst_tab = parse_bytes(
        b".. code-block:: python\n\n\tdef f():\n\t=====\n\treturn 1\n", kind="rst"
    )
    assert len(rst_tab.blocks) == 1
    assert "def f():" in rst_tab.blocks[0].text

    # P3-1: UTF-8 BOM stripped when HTML <meta charset="utf-8"> or MHTML charset=utf-8 is declared.
    bom_html = parse_bytes(b'\xef\xbb\xbf<meta charset="utf-8"><p>Hello</p>', kind="html")
    assert [(b.text, b.locator.paragraph) for b in bom_html.blocks] == [("Hello", 0)]

    bom_mht = parse_bytes(
        b"MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
        b"\xef\xbb\xbfFirst paragraph\r\n\r\nSecond paragraph\r\n",
        kind="mht",
    )
    assert [b.text for b in bom_mht.blocks] == ["First paragraph", "Second paragraph"]


# ---------------------------------------------------------------------------
# Group 3 regression tests: CHM, EPUB, DOC
# ---------------------------------------------------------------------------


def _build_ole2_for_doc(
    streams: dict[str, bytes], *, cyclic_stream: tuple[str, int] | None = None
) -> bytes:
    """Build a minimal CFBF v3 OLE2 container with regular (>=4096 B) streams."""
    import math

    end_of_chain = 0xFFFFFFFE
    freesect = 0xFFFFFFFF
    fatsect = 0xFFFFFFFD
    nostream = 0xFFFFFFFF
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
    fat_entries: list[int] = [end_of_chain]

    for name, stored, orig_len in padded:
        start_sec = len(fat_entries)
        n_sec = len(stored) // sector_size
        for i in range(n_sec):
            data_sectors.append(stored[i * sector_size : (i + 1) * sector_size])
            if cyclic_stream is not None and name == cyclic_stream[0] and i + 1 == n_sec:
                fat_entries.append(start_sec)
            else:
                fat_entries.append(start_sec + i + 1 if i + 1 < n_sec else end_of_chain)
        reported_size = cyclic_stream[1] if cyclic_stream and name == cyclic_stream[0] else orig_len
        stream_meta.append((name, start_sec, reported_size))

    fat_sec_count = 1
    while math.ceil((len(fat_entries) + fat_sec_count) / 128) > fat_sec_count:
        fat_sec_count += 1
    fat_start = len(fat_entries)
    for _ in range(fat_sec_count):
        fat_entries.append(fatsect)
    while len(fat_entries) < fat_sec_count * 128:
        fat_entries.append(freesect)
    fat_bytes = struct.pack(f"<{len(fat_entries)}I", *fat_entries)

    def dir_entry(
        name: str,
        obj_type: int,
        start_sec: int,
        size: int,
        *,
        right: int = nostream,
        child: int = nostream,
    ) -> bytes:
        utf16 = (name + "\x00").encode("utf-16-le")
        return struct.pack(
            "<64sHBBIII16sIQQIIQ",
            utf16.ljust(64, b"\x00"),
            len(utf16),
            obj_type,
            1,
            nostream,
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

    entries = [dir_entry("Root Entry", 5, end_of_chain, 0, child=1 if stream_meta else nostream)]
    for idx, (name, start_sec, size) in enumerate(stream_meta, start=1):
        right = idx + 1 if idx < len(stream_meta) else nostream
        entries.append(dir_entry(name, 2, start_sec, max(size, 4096), right=right))
    while len(entries) < 4:
        entries.append(b"\x00" * 128)
    dir_sector = b"".join(entries)

    difat = [fat_start + i for i in range(fat_sec_count)] + [freesect] * (109 - fat_sec_count)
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
        end_of_chain,
        0,
        end_of_chain,
        0,
    ) + struct.pack("<109I", *difat)
    return header + dir_sector + b"".join(data_sectors) + fat_bytes


def _build_word97_doc_bytes(
    pieces: list[tuple[int, int, bool]],
    wd_text_payload: bytes,
    *,
    ccp_text: int,
    extra_streams: dict[str, bytes] | None = None,
    cyclic_stream: tuple[str, int] | None = None,
) -> bytes:
    wd = bytearray(0x400)
    struct.pack_into("<HH", wd, 0x0000, 0xA5EC, 0x00C1)
    struct.pack_into("<H", wd, 0x000A, 0x0200)  # use 1Table
    csw, cslw, cb_rg_fc_lcb = 14, 22, 93
    struct.pack_into("<H", wd, 0x0020, csw)
    cslw_pos = 0x0022 + 2 * csw
    struct.pack_into("<H", wd, cslw_pos, cslw)
    cb_pos = cslw_pos + 2 + 4 * cslw
    struct.pack_into("<H", wd, cb_pos, cb_rg_fc_lcb)
    struct.pack_into("<I", wd, cslw_pos + 2 + 3 * 4, ccp_text)
    wd.extend(wd_text_payload)

    cps = [0]
    pcds: list[bytes] = []
    for byte_off, unit_len, compressed in pieces:
        fc_raw = (byte_off * 2) | 0x40000000 if compressed else byte_off
        cps.append(cps[-1] + unit_len)
        pcds.append(struct.pack("<HIH", 0, fc_raw, 0))
    plc = struct.pack(f"<{len(cps)}I", *cps) + b"".join(pcds)
    clx = struct.pack("<BI", 0x02, len(plc)) + plc
    tbl = b"\x00" * 16 + clx
    struct.pack_into("<II", wd, cb_pos + 2 + 33 * 8, 16, len(clx))

    streams = {"WordDocument": bytes(wd), "1Table": tbl}
    if extra_streams:
        streams.update(extra_streams)
    return _build_ole2_for_doc(streams, cyclic_stream=cyclic_stream)


def test_chm_u_p0_05_decompression_limit_uses_archive_ratio() -> None:
    chm_bomb = _build_chm_bytes(
        {},
        sec1_files={"/a.htm": b"<p>ok</p>"},
        extra_sec1_span=("/huge.htm", 0, 5 * 1024 * 1024),
    )
    assert len(chm_bomb) < 16 * 1024
    with pytest.raises(ParseError) as exc:
        parse_bytes(chm_bomb, kind="chm")
    assert exc.value.code == ErrorCode.FILE_TOO_LARGE


def test_chm_u_p0_08_lzx_eof_and_reset_table_validation() -> None:
    from docloc.parsers.chm import _LzxBitReader

    reader = _LzxBitReader(b"")
    assert reader.peek(11) == 0
    with pytest.raises(ParseError) as read_exc:
        reader.read(1)
    assert read_exc.value.code == ErrorCode.CORRUPT_DOCUMENT

    reader2 = _LzxBitReader(b"")
    assert reader2.peek(8) == 0
    with pytest.raises(ParseError) as skip_exc:
        reader2.skip(1)
    assert skip_exc.value.code == ErrorCode.CORRUPT_DOCUMENT

    reader3 = _LzxBitReader(b"\x01\x02")
    with pytest.raises(ParseError) as seek_exc:
        reader3.seek(999999)
    assert seek_exc.value.code == ErrorCode.CORRUPT_DOCUMENT

    for kwargs in (
        {"reset_interval_units": 0},
        {"reset_offsets": [0, 999999]},
        {"reset_offsets": [2, 0]},
    ):
        bad_chm = _build_chm_bytes({}, sec1_files={"/a.htm": b"<p>hi</p>"}, **kwargs)
        with pytest.raises(ParseError) as rt_exc:
            parse_bytes(bad_chm, kind="chm")
        assert rt_exc.value.code == ErrorCode.CORRUPT_DOCUMENT


def test_chm_u_p1_08_read_aligned_bytes_odd_tail() -> None:
    from docloc.parsers.chm import _LzxBitReader

    reader = _LzxBitReader(b"\x01\x02\x03")
    assert reader.read(16) == 0x0201
    assert reader.read_aligned_bytes(1) == b"\x03"

    reader_one = _LzxBitReader(b"\xaa")
    assert reader_one.peek(16) == 0x00AA
    assert reader_one.read_aligned_bytes(1) == b"\xaa"
    with pytest.raises(ParseError) as exc:
        reader_one.read_aligned_bytes(1)
    assert exc.value.code == ErrorCode.CORRUPT_DOCUMENT

    reader_eof = _LzxBitReader(b"\x11\x22\x33")
    reader_eof.ensure(48)
    assert reader_eof.read(16) == 0x2211
    assert reader_eof.read_aligned_bytes(1) == b"\x33"


@pytest.mark.parametrize(
    ("lcid", "encoding", "snippet"),
    [
        (0x0409, "cp1252", "Café résumé"),
        (0x0411, "cp932", "日本語ヘルプ"),
        (0x0404, "cp950", "繁體中文說明"),
    ],
)
def test_chm_u_p1_09_lcid_encoding_selection(lcid: int, encoding: str, snippet: str) -> None:
    chm = _build_chm_bytes({"/topic.htm": f"<p>{snippet}</p>".encode(encoding)}, lcid=lcid)
    doc = parse_bytes(chm, kind="chm")
    assert [b.text for b in doc.blocks] == [snippet]


def test_chm_u_p1_09_itsp_lcid_fallback_and_bad_hhc_degrades() -> None:
    # ITSF LCID=0 falls back to ITSP offset 48 LCID=0x0411 (Shift-JIS).
    sjis = "ヘルプ本文".encode("cp932")
    chm_itsp = _build_chm_bytes({"/t.htm": b"<p>" + sjis + b"</p>"}, lcid=0, itsp_lcid=0x0411)
    doc_itsp = parse_bytes(chm_itsp, kind="chm")
    assert [b.text for b in doc_itsp.blocks] == ["ヘルプ本文"]

    # Invalid .hhc encoding with unknown LCID skips TOC ordering gracefully and records diagnostic.
    chm_bad_hhc = _build_chm_bytes(
        {"/toc.hhc": b"\x80\x81\xfe\xff\xfd", "/a.htm": b"<p>Topic OK</p>"},
        lcid=0,
    )
    doc_bad_hhc = parse_bytes(
        chm_bad_hhc,
        kind="chm",
        options=ParseOptions(encoding_fallbacks=("utf-8",)),
    )
    assert [b.text for b in doc_bad_hhc.blocks] == ["Topic OK"]
    assert any(
        "skipped CHM TOC" in d and "UNSUPPORTED_ENCODING" in d for d in doc_bad_hhc.diagnostics
    )


def test_chm_u_p1_10_unclosed_nested_object_in_hhc() -> None:
    hhc = (
        b"<html><body><ul>"
        b'<li><object type="text/sitemap">'
        b'<param name="Name" value="Parent Topic">'
        b'<param name="Local" value="parent.htm">'
        b'<ul><li><object type="text/sitemap">'
        b'<param name="Name" value="Child Topic">'
        b'<param name="Local" value="child.htm">'
        b"</li></ul>"
        b"</ul></body></html>"
    )
    chm = _build_chm_bytes(
        {
            "/toc.hhc": hhc,
            "/child.htm": b"<p>Child body</p>",
            "/parent.htm": b"<p>Parent body</p>",
        }
    )
    doc = parse_bytes(chm, kind="chm")
    assert [(b.locator.page, b.heading, b.text) for b in doc.blocks] == [
        (1, "Parent Topic", "Parent body"),
        (2, "Child Topic", "Child body"),
    ]


def test_chm_u_p2_16_subdir_hhc_relative_local_links() -> None:
    hhc = (
        b"<html><body><ul>"
        b'<li><object type="text/sitemap"><param name="Name" value="Intro">'
        b'<param name="Local" value="intro.htm"></object></li>'
        b'<li><object type="text/sitemap"><param name="Name" value="Next">'
        b'<param name="Local" value="sub/next.htm"></object></li>'
        b"</ul></body></html>"
    )
    chm = _build_chm_bytes(
        {
            "/docs/toc.hhc": hhc,
            "/docs/sub/next.htm": b"<p>Second</p>",
            "/docs/intro.htm": b"<p>First</p>",
        }
    )
    doc = parse_bytes(chm, kind="chm")
    assert [(b.locator.page, b.heading, b.text) for b in doc.blocks] == [
        (1, "Intro", "First"),
        (2, "Next", "Second"),
    ]


@pytest.mark.parametrize("bad_z2", [17, 18, 19])
def test_chm_u_p2_17_lzx_read_lengths_rejects_invalid_z2(bad_z2: int) -> None:
    from docloc.parsers.chm import _LzxDecompressor

    pre_lens = [5] * 20
    pre_codes = _canonical_codes(pre_lens, max_bits=16)
    writer = _LzxBitWriter()
    for length in pre_lens:
        writer.write(length, 4)
    writer.write(*pre_codes[19])
    writer.write(0, 1)  # run = 4
    writer.write(*pre_codes[bad_z2])

    dec = _LzxDecompressor(writer.to_bytes(), window_bits=15, reset_interval=0)
    lens = [0] * 16
    with pytest.raises(ParseError) as exc:
        dec._read_lengths(lens, 0, 16)
    assert exc.value.code == ErrorCode.CORRUPT_DOCUMENT


def test_chm_u_p2_18_pmgl_fallback_encoding_and_backslash_basename() -> None:
    chm_gb = _build_chm_bytes(
        {"/帮助.htm": "<p>中文</p>".encode("gb18030")},
        lcid=0x0804,
        raw_name_encoding="gb18030",
    )
    doc_gb = parse_bytes(chm_gb, kind="chm")
    assert doc_gb.blocks[0].heading == "帮助.htm"

    chm_bs = _build_chm_bytes({"\\docs\\guide.htm": b"<p>Body</p>"})
    doc_bs = parse_bytes(chm_bs, kind="chm")
    assert doc_bs.blocks[0].heading == "guide.htm"


def test_chm_u_p3_11_itsf_v3_min_header_len() -> None:
    chm_bad_hdr = _build_chm_bytes({"/a.htm": b"<p>hi</p>"}, itsf_header_len=88)
    with pytest.raises(ParseError) as exc:
        parse_bytes(chm_bad_hdr, kind="chm")
    assert exc.value.code == ErrorCode.CORRUPT_DOCUMENT


def test_epub_u_p0_05_zip_budget_blocks_small_bomb_default_options() -> None:
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="c.opf"/></rootfiles></container>',
        )
        zf.writestr(
            "c.opf",
            '<package><manifest><item id="a" href="a.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="a"/></spine></package>',
        )
        zf.writestr("a.xhtml", "<html><body><p>" + ("A" * (5 * 1024 * 1024)) + "</p></body></html>")
    bomb = bomb_buf.getvalue()
    assert len(bomb) < 16 * 1024
    with pytest.raises(ParseError) as exc:
        parse_bytes(bomb, kind="epub")
    assert exc.value.code == ErrorCode.FILE_TOO_LARGE


def test_epub_u_p1_11_path_normalization_and_traversal_rejection() -> None:
    from docloc.parsers.epub import _normalize_archive_path, _zip_member_key

    assert _normalize_archive_path("", "/../outside.xhtml") is None
    assert _normalize_archive_path("OEBPS", "/../outside.xhtml") is None
    assert _normalize_archive_path("", "OEBPS\\text\\ch1.xhtml") == "OEBPS/text/ch1.xhtml"
    assert _zip_member_key("/../outside.xhtml") is None
    assert _zip_member_key("OEBPS\\text\\ch1.xhtml") == "oebps/text/ch1.xhtml"

    # Backslash member + backslash encryption.xml URI must detect DRM.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            "<container><rootfiles>"
            '<rootfile full-path="OEBPS\\content.opf"/>'
            "</rootfiles></container>",
        )
        zf.writestr(
            "META-INF/encryption.xml",
            '<encryption xmlns:enc="http://www.w3.org/2001/04/xmlenc#">'
            '<enc:EncryptedData><enc:EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>'
            '<enc:CipherData><enc:CipherReference URI="OEBPS\\text\\ch1.xhtml"/></enc:CipherData>'
            "</enc:EncryptedData></encryption>",
        )
        zf.writestr(
            "OEBPS\\content.opf",
            '<package><manifest><item id="c1" href="text\\ch1.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr("OEBPS\\text\\ch1.xhtml", "<html><body><p>secret</p></body></html>")
    with pytest.raises(ParseError) as exc:
        parse_bytes(buf.getvalue(), kind="epub")
    assert exc.value.code == ErrorCode.ENCRYPTED_DOCUMENT


def test_epub_u_p1_12_malformed_encryption_and_encrypted_nav_ncx() -> None:
    with pytest.raises(ParseError) as bad_enc:
        parse_bytes(_build_epub_bytes(encryption_xml="<encryption><broken"), kind="epub")
    assert bad_enc.value.code == ErrorCode.CORRUPT_DOCUMENT

    for epub3, enc_target in ((True, "OEBPS/nav.xhtml"), (False, "OEBPS/toc.ncx")):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "META-INF/container.xml",
                "<container><rootfiles>"
                '<rootfile full-path="OEBPS/content.opf"/>'
                "</rootfiles></container>",
            )
            zf.writestr(
                "META-INF/encryption.xml",
                '<encryption xmlns:enc="http://www.w3.org/2001/04/xmlenc#">'
                '<enc:EncryptedData><enc:EncryptionMethod '
                'Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>'
                f'<enc:CipherData><enc:CipherReference URI="{enc_target}"/></enc:CipherData>'
                "</enc:EncryptedData></encryption>",
            )
            nav_item = (
                '<item id="nav" href="nav.xhtml" '
                'media-type="application/xhtml+xml" properties="nav"/>'
                if epub3
                else '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            )
            spine_attr = "" if epub3 else ' toc="ncx"'
            zf.writestr(
                "OEBPS/content.opf",
                f"<package><manifest>{nav_item}"
                '<item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
                f'<spine{spine_attr}><itemref idref="c1"/></spine></package>',
            )
            zf.writestr(enc_target, b"\xff\xfe\xfd\x80\x81garbage")
            zf.writestr("OEBPS/ch1.xhtml", "<html><body><p>OK</p></body></html>")
        with pytest.raises(ParseError) as exc:
            parse_bytes(
                buf.getvalue(),
                kind="epub",
                options=ParseOptions(encoding_fallbacks=("utf-8",)),
            )
        assert exc.value.code == ErrorCode.ENCRYPTED_DOCUMENT


def test_epub_u_p2_19_p2_20_p3_09_nav_title_and_error_truncation() -> None:
    # role="doc-toc" recognized and nested <dc:title> preserved.
    buf_role = io.BytesIO()
    with zipfile.ZipFile(buf_role, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="c.opf"/></rootfiles></container>',
        )
        zf.writestr(
            "c.opf",
            '<package xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<metadata><dc:title>My <span>Great</span> Book</dc:title></metadata>"
            "<manifest>"
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr(
            "nav.xhtml",
            '<html><body><nav epub:type="landmarks"><a href="ch1.xhtml">Wrong Landmark</a></nav>'
            '<nav role="doc-toc"><a href="ch1.xhtml">Real Role TOC</a></nav></body></html>',
        )
        zf.writestr("ch1.xhtml", "<html><body><p>Body</p></body></html>")
    doc_role = parse_bytes(buf_role.getvalue(), kind="epub")
    assert any("title: My Great Book" in d for d in doc_role.diagnostics)
    assert doc_role.blocks[0].heading == "Real Role TOC"

    # Landmarks-only <nav> must NOT be used as TOC fallback.
    buf_land = io.BytesIO()
    with zipfile.ZipFile(buf_land, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="c.opf"/></rootfiles></container>',
        )
        zf.writestr(
            "c.opf",
            "<package><manifest>"
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr(
            "nav.xhtml",
            '<html><body><nav epub:type="landmarks">'
            '<a href="ch1.xhtml">Cover Landmark</a></nav></body></html>',
        )
        zf.writestr("ch1.xhtml", "<html><body><p>Body</p></body></html>")
    doc_land = parse_bytes(buf_land.getvalue(), kind="epub")
    assert doc_land.blocks[0].heading == "Chapter 1"

    # Missing OPF error message truncates long path.
    long_opf = "a" * 500 + ".opf"
    buf_miss = io.BytesIO()
    with zipfile.ZipFile(buf_miss, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            f'<container><rootfiles><rootfile full-path="{long_opf}"/></rootfiles></container>',
        )
    with pytest.raises(ParseError) as miss_exc:
        parse_bytes(buf_miss.getvalue(), kind="epub")
    assert miss_exc.value.code == ErrorCode.CORRUPT_DOCUMENT
    assert len(str(miss_exc.value)) < 300


def test_doc_u_p0_06_ole2_budget_lazy_data_and_piece_bomb(monkeypatch: pytest.MonkeyPatch) -> None:
    import olefile

    # 1. Overlapping piece table bomb: 100 pieces referencing the same 4096 bytes.
    chunk = b"A" * 4096
    pieces = [(0x400, 4096, True) for _ in range(100)]
    bomb_doc = _build_word97_doc_bytes(pieces, chunk, ccp_text=100 * 4096)
    assert len(bomb_doc) < 16 * 1024
    with pytest.raises(ParseError) as bomb_exc:
        parse_bytes(bomb_doc, kind="doc")
    assert bomb_exc.value.code == ErrorCode.FILE_TOO_LARGE

    # 2. Unreferenced Data stream (2 MiB) must NOT be opened lazily.
    orig_open = olefile.OleFileIO.openstream
    opened_streams: list[str] = []

    def tracking_open(self: object, filename: str | list[str]) -> object:
        name = "/".join(filename) if isinstance(filename, list) else filename
        opened_streams.append(name)
        return orig_open(self, filename)  # type: ignore[arg-type]

    monkeypatch.setattr(olefile.OleFileIO, "openstream", tracking_open)
    valid_text = b"Lazy Data Check\r"
    doc_with_data = _build_word97_doc_bytes(
        [(0x400, len(valid_text), True)],
        valid_text,
        ccp_text=len(valid_text),
        extra_streams={"Data": b"\x00" * (2 * 1024 * 1024)},
    )
    parsed = parse_bytes(doc_with_data, kind="doc")
    assert [b.text for b in parsed.blocks] == ["Lazy Data Check"]
    assert "Data" not in opened_streams
    monkeypatch.setattr(olefile.OleFileIO, "openstream", orig_open)

    # 3. Cyclic/oversized WordDocument stream must raise FILE_TOO_LARGE.
    cyclic_doc = _build_word97_doc_bytes(
        [(0x400, len(valid_text), True)],
        valid_text,
        ccp_text=len(valid_text),
        cyclic_stream=("WordDocument", 5 * 1024 * 1024),
    )
    with pytest.raises(ParseError) as cyclic_exc:
        parse_bytes(cyclic_doc, kind="doc")
    assert cyclic_exc.value.code == ErrorCode.FILE_TOO_LARGE


def test_doc_u_p1_26_papx_fkp_excludes_cpara_byte() -> None:
    from docloc.parsers.doc import _load_papx_lookup

    wd = bytearray(512)
    # 1 paragraph spanning [0, 100), b_offset=252 -> papx_off=504.
    # cb=4 -> grp_start=505, grp_len=7 -> grp_start+grp_len=512 (overlaps cpara at 511!).
    struct.pack_into("<II", wd, 0, 0, 100)
    wd[8] = 252
    wd[504] = 4  # cb words
    wd[505:507] = b"\x00\x00"  # istd
    struct.pack_into("<HB", wd, 507, 0x2416, 1)  # sprmPFInTable=1
    wd[511] = 1  # cpara

    plc = struct.pack("<III", 0, 100, 0)
    lookup = _load_papx_lookup(bytes(wd), plc, None, 0, len(plc))
    assert lookup.lookup(50) is None


def test_doc_u_p2_09_p2_10_p2_11a_p2_12_p3_07_regressions() -> None:
    from docloc.parsers.doc import (
        _clean_fragment,
        _looks_like_html,
        _PapFlags,
        _PapxLookup,
        _parse_grpprl,
        _strip_field_instructions,
    )

    # U-P2-09: overlapping spans must use prefix_max_end.
    lookup = _PapxLookup(
        [
            (0, 100, _PapFlags(in_table=True, itap=1)),
            (10, 20, _PapFlags(in_table=False, itap=0)),
        ]
    )
    hit = lookup.lookup(50)
    assert hit is not None and hit.in_table is True

    # U-P2-10: non-breaking hyphen \x1e -> '-', soft hyphen \x1f dropped.
    assert _clean_fragment("foo\x1ebar\x1fbaz") == "foo-barbaz"

    # U-P2-11a: UTF-8 BOM RTF + UTF-32 BOM / comments / <?xml?> HTML detection.
    rtf_doc = parse_bytes(b"\xef\xbb\xbf{\\rtf1\\ansi Hello BOM RTF\\par}", kind="doc")
    assert [b.text for b in rtf_doc.blocks] == ["Hello BOM RTF"]

    assert _looks_like_html(b"\xff\xfe\x00\x00" + "<html><body>x</body></html>".encode("utf-32-le"))
    assert _looks_like_html(b"\x00\x00\xfe\xff" + "<html><body>x</body></html>".encode("utf-32-be"))
    assert _looks_like_html(b'<?xml version="1.0"?><!-- lead --><html><body>x</body></html>')
    html_doc = parse_bytes(
        b'<?xml version="1.0"?><!-- lead --><html><body><p>XML HTML</p></body></html>',
        kind="doc",
    )
    assert [b.text for b in html_doc.blocks] == ["XML HTML"]

    # U-P2-12: balanced field drops instruction; unclosed 0x13 preserves trailing text.
    balanced = [(ch, i) for i, ch in enumerate("A\x13PAGE\x147\x15B")]
    vis_bal, unclosed_bal = _strip_field_instructions(balanced)
    assert "".join(ch for ch, _ in vis_bal) == "A7B"
    assert unclosed_bal is False

    unclosed = [(ch, i) for i, ch in enumerate("Start\x13FIELD KeepMe")]
    vis_unc, unclosed_flag = _strip_field_instructions(unclosed)
    assert "".join(ch for ch, _ in vis_unc) == "StartFIELD KeepMe"
    assert unclosed_flag is True

    # U-P3-07: sprmPHugePapx explicit 0 values clear earlier in_table/is_ttp/itap.
    nested = (
        struct.pack("<HB", 0x2416, 0)
        + struct.pack("<HB", 0x2417, 0)
        + struct.pack("<Hi", 0x6649, 0)
    )
    data_stream = struct.pack("<H", len(nested)) + nested
    outer = (
        struct.pack("<HB", 0x2416, 1)
        + struct.pack("<HB", 0x2417, 1)
        + struct.pack("<Hi", 0x6649, 2)
        + struct.pack("<HI", 0x6646, 0)
    )
    flags = _parse_grpprl(outer, lambda: data_stream)
    assert flags == _PapFlags(in_table=False, is_ttp=False, itap=0)


# ---------------------------------------------------------------------------
# Phase 4 residual re-review regression tests
# ---------------------------------------------------------------------------


def test_base_zip_dtd_scan_all_extensions_and_forbidden_utf7_hz() -> None:
    from docloc.parsers.base import is_safe_web_encoding, validate_zip_archive

    # Arbitrary non-XML extensions carrying DTD/ENTITY bombs must be rejected.
    for member in (
        "xl/worksheets/sheet1.foo",
        "xl/sharedStrings.foo",
        "custom/payload.bin",
        "ppt/printerSettings/printerSettings1.bin",
    ):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                member,
                '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol5 "&lol4;&lol4;">]><x/>',
            )
        with pytest.raises(ParseError) as exc:
            validate_zip_archive(buf.getvalue(), ParseOptions(), reject_xml_dtd=True)
        assert exc.value.code == ErrorCode.CORRUPT_DOCUMENT

    # Harmless Apple plist DOCTYPE in printerSettings*.bin (python-pptx template) passes.
    plist_buf = io.BytesIO()
    with zipfile.ZipFile(plist_buf, "w") as zf:
        zf.writestr(
            "ppt/printerSettings/printerSettings1.bin",
            b'\x02\x00\x00\x00<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            b'"http://www.apple.com/DTDs/PropertyList-1.0.dtd"><plist/>',
        )
    validate_zip_archive(plist_buf.getvalue(), ParseOptions(), reject_xml_dtd=True)

    # UTF-7 / HZ encodings must be rejected as unsafe web encodings.
    for enc in ("utf-7", "utf_7", "utf7", "UTF-7", "hz", "hz-gb-2312"):
        assert is_safe_web_encoding(enc) is False

    # HTML and MHTML must ignore declared utf-7 charset.
    utf7_html = b'<meta charset="utf-7"><p>+ADw-script+AD4-</p>'
    doc_html = parse_bytes(utf7_html, kind="html")
    assert "+ADw-script+AD4-" in doc_html.blocks[0].text
    assert all("utf-7" not in d.lower() for d in doc_html.diagnostics)

    utf7_mht = (
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: text/html; charset=utf-7\r\n\r\n"
        b"<p>+ADw-b+AD4-plain+ADw-/b+AD4-</p>\r\n"
    )
    doc_mht = parse_bytes(utf7_mht, kind="mhtml")
    assert "+ADw-b+AD4-plain+ADw-/b+AD4-" in doc_mht.blocks[0].text


def test_chm_lcid_0409_chinese_gbk_vs_cp1252_and_duplicate_reset_offsets() -> None:
    # 1. lcid=0x0409 + GBK HTML (no <meta charset>) decodes to crisp Chinese.
    chm_html = _build_chm_bytes(
        {"/topic.htm": "<html><body><p>中文帮助文档</p></body></html>".encode("gb18030")},
        lcid=0x0409,
    )
    assert [b.text for b in parse_bytes(chm_html, kind="chm").blocks] == ["中文帮助文档"]

    # 2. lcid=0x0409 + GBK PMGL entry name + GBK HHC title decodes to crisp Chinese.
    hhc_gb = (
        '<html><body><ul><li><object type="text/sitemap">'
        '<param name="Name" value="快速入门">'
        '<param name="Local" value="帮助.htm">'
        "</object></li></ul></body></html>"
    ).encode("gb18030")
    chm_pmgl_hhc = _build_chm_bytes(
        {
            "/toc.hhc": hhc_gb,
            "/帮助.htm": "<html><body><p>正文内容测试</p></body></html>".encode("gb18030"),
        },
        lcid=0x0409,
        raw_name_encoding="gb18030",
    )
    doc_pmgl = parse_bytes(chm_pmgl_hhc, kind="chm")
    assert [(b.heading, b.text) for b in doc_pmgl.blocks] == [("快速入门", "正文内容测试")]

    # 3. itsf_lcid=0x0409 with itsp_lcid=0x0804 prefers Chinese ITSP LCID.
    chm_itsp_cn = _build_chm_bytes(
        {
            "/toc.hhc": hhc_gb,
            "/帮助.htm": "<html><body><p>目录语言测试</p></body></html>".encode("gb18030"),
        },
        lcid=0x0409,
        itsp_lcid=0x0804,
        raw_name_encoding="gb18030",
    )
    doc_itsp_cn = parse_bytes(chm_itsp_cn, kind="chm")
    assert [(b.heading, b.text) for b in doc_itsp_cn.blocks] == [("快速入门", "目录语言测试")]

    # 4. lcid=0x0409 with genuine CP1252 bytes still decodes cleanly as cp1252.
    chm_en = _build_chm_bytes(
        {"/en.htm": b"<p>caf\xe9 and don\x92t</p>"},
        lcid=0x0409,
    )
    assert [b.text for b in parse_bytes(chm_en, kind="chm").blocks] == ["café and don’t"]

    # 5. Duplicate reset_offsets ([0, 0, ...]) must be rejected as CORRUPT_DOCUMENT.
    dup_rt_chm = _build_chm_bytes(
        {},
        sec1_files={"/a.htm": b"<p>hi</p>"},
        reset_offsets=[0, 0, 0],
    )
    with pytest.raises(ParseError) as rt_exc:
        parse_bytes(dup_rt_chm, kind="chm")
    assert rt_exc.value.code == ErrorCode.CORRUPT_DOCUMENT


def test_epub_encryption_xml_rejects_dtd_keeps_xhtml_doctype_and_truncates_path() -> None:
    # 1. META-INF/encryption.xml with DTD/ENTITY is rejected.
    bad_enc = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE encryption [<!ENTITY x "boom">]>'
        '<encryption xmlns:enc="http://www.w3.org/2001/04/xmlenc#"/>'
    )
    with pytest.raises(ParseError) as dtd_exc:
        parse_bytes(_build_epub_bytes(encryption_xml=bad_enc), kind="epub")
    assert dtd_exc.value.code == ErrorCode.CORRUPT_DOCUMENT

    # 2. Spine XHTML with legacy DOCTYPE still parses cleanly.
    buf_dt = io.BytesIO()
    with zipfile.ZipFile(buf_dt, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="c.opf"/></rootfiles></container>',
        )
        zf.writestr(
            "c.opf",
            '<package><manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr(
            "c1.xhtml",
            '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
            '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
            "<html><body><p>Legacy OK</p></body></html>",
        )
    assert [b.text for b in parse_bytes(buf_dt.getvalue(), kind="epub").blocks] == ["Legacy OK"]

    # 3. Long DRM-encrypted chapter path is truncated in error message.
    long_ch = "x" * 500 + ".xhtml"
    buf_drm = io.BytesIO()
    with zipfile.ZipFile(buf_drm, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="c.opf"/></rootfiles></container>',
        )
        zf.writestr(
            "META-INF/encryption.xml",
            '<encryption xmlns:enc="http://www.w3.org/2001/04/xmlenc#">'
            '<enc:EncryptedData><enc:EncryptionMethod '
            'Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>'
            f'<enc:CipherData><enc:CipherReference URI="{long_ch}"/></enc:CipherData>'
            "</enc:EncryptedData></encryption>",
        )
        zf.writestr(
            "c.opf",
            f'<package><manifest><item id="c1" href="{long_ch}" '
            'media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr(long_ch, b"encrypted")
    with pytest.raises(ParseError) as drm_exc:
        parse_bytes(buf_drm.getvalue(), kind="epub")
    assert drm_exc.value.code == ErrorCode.ENCRYPTED_DOCUMENT
    assert len(str(drm_exc.value)) < 300


