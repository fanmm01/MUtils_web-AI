"""1-to-1 regression tests for RTF, HTML, MHTML, text/Markdown, and RST parsers."""

from __future__ import annotations

import base64
import codecs
import time
from email.message import Message

import pytest

from docloc import ErrorCode, LocatorKind, ParseError, ParseOptions, parse_bytes
from docloc.parsers.html import decode_html, parse_html_blocks
from docloc.parsers.mhtml import MhtmlParser
from docloc.parsers.rtf import RtfParser, parse_rtf_blocks
from docloc.parsers.text import TextParser, decode_text

# ---------------------------------------------------------------------------
# RTF: U-P0-07, U-P1-13..16, U-P2-11, U-P3-08
# ---------------------------------------------------------------------------


def test_rtf_capability_builtin_and_validation_in_both_entrypoints() -> None:
    parser = RtfParser()
    cap = parser.check_capability("rtf")
    assert cap.available is True

    valid = rb"{\rtf1\ansi Hello world\par}"
    doc = parser.parse(valid, ParseOptions())
    assert [b.text for b in doc.blocks] == ["Hello world"]
    assert doc.diagnostics == ["parsed RTF document via built-in reader"]

    # BOM + leading ASCII whitespace before {\rtf accepted.
    bom_rtf = codecs.BOM_UTF8 + b"  \r\n{\\rtf1\\ansi With BOM\\par}"
    assert [b.text for b in parse_rtf_blocks(bom_rtf, ParseOptions())] == ["With BOM"]

    # Both parse_rtf_blocks and RtfParser.parse enforce max_bytes and {\rtf magic.
    opts_small = ParseOptions(max_bytes=10)
    with pytest.raises(ParseError) as exc1:
        parse_rtf_blocks(valid, opts_small)
    assert exc1.value.code == ErrorCode.FILE_TOO_LARGE
    with pytest.raises(ParseError) as exc2:
        parser.parse(valid, opts_small)
    assert exc2.value.code == ErrorCode.FILE_TOO_LARGE

    for bad in (b"not rtf", b"", codecs.BOM_UTF8 + b"   plain text"):
        with pytest.raises(ParseError) as b1:
            parse_rtf_blocks(bad, ParseOptions())
        assert b1.value.code == ErrorCode.CORRUPT_DOCUMENT
        with pytest.raises(ParseError) as b2:
            parser.parse(bad, ParseOptions())
        assert b2.value.code == ErrorCode.CORRUPT_DOCUMENT


def test_rtf_codepages_fonttbl_after_and_multibyte_hex() -> None:
    # \ansicpg936 appearing AFTER {\fonttbl...} still governs body hex pairs.
    gbk_bytes = "中文测试".encode("gb18030")
    gbk_hex = b"".join(f"\\'{b:02x}".encode("ascii") for b in gbk_bytes)
    rtf_after = rb"{\rtf1\ansi{\fonttbl{\f0\fnil SimSun;}}\ansicpg936 " + gbk_hex + rb"\par}"
    assert [b.text for b in parse_bytes(rtf_after, kind="rtf").blocks] == ["中文测试"]

    # \fN\fcharsetM switches codepage inside body and restores outer group on '}'.
    sjis_hex = b"".join(f"\\'{b:02x}".encode("ascii") for b in "あ".encode("cp932"))
    big5_hex = b"".join(f"\\'{b:02x}".encode("ascii") for b in "中".encode("cp950"))
    cp1251_hex = b"".join(f"\\'{b:02x}".encode("ascii") for b in "Привет".encode("cp1251"))
    utf8_hex = b"".join(f"\\'{b:02x}".encode("ascii") for b in "café".encode())
    rtf_multi = (
        rb"{\rtf1\ansi{\fonttbl"
        rb"{\f1\fcharset128 MS Gothic;}"
        rb"{\f2\fcharset136 MingLiU;}"
        rb"{\f3\fcharset204 Arial;}"
        rb"}{\f1 " + sjis_hex + rb"} {\f2 " + big5_hex + rb"} {\f3 " + cp1251_hex + rb"}\par}"
    )
    assert [b.text for b in parse_bytes(rtf_multi, kind="rtf").blocks] == ["あ 中 Привет"]

    rtf_utf8 = rb"{\rtf1\ansicpg65001 " + utf8_hex + rb"\par}"
    assert [b.text for b in parse_bytes(rtf_utf8, kind="rtf").blocks] == ["café"]

    # \mac, \pc, \pca codepage switches.
    assert [b.text for b in parse_bytes(rb"{\rtf1\mac \'8e}", kind="rtf").blocks] == ["é"]
    assert [b.text for b in parse_bytes(rb"{\rtf1\pc \'82}", kind="rtf").blocks] == ["é"]
    assert [b.text for b in parse_bytes(rb"{\rtf1\pca \'82}", kind="rtf").blocks] == ["é"]

    # Truncated trailing \' or \'x never crashes.
    assert [b.text for b in parse_bytes(rb"{\rtf1\ansi ok\'", kind="rtf").blocks] == ["ok"]
    assert [b.text for b in parse_bytes(rb"{\rtf1\ansi ok\'a", kind="rtf").blocks] == ["ok"]


def test_rtf_destinations_bin_unicode_surrogates_and_symbols() -> None:
    rtf = (
        rb"{\rtf1\ansi"
        rb"{\fonttbl{\f0 Arial;}}"
        rb"{\colortbl;\red0\green0\blue0;}"
        rb"{\stylesheet{\s0 Normal;}}"
        rb"{\info{\title Secret Title}{\author Secret Author}}"
        rb"{\xmlnstbl{\xmlns1 urn:test}}"
        rb"{\revtbl{Unknown;}}"
        rb"{\rsidtbl \rsid123}"
        rb"{\latentstyles\lsdstimax267}"
        rb"{\themedata 010203}"
        rb"{\datastore 040506}"
        rb"{\colorschememapping 070809}"
        rb"{\listtable{\list\listid1}}"
        rb"{\listoverridetable{\listoverride\listid1}}"
        rb"{\*\unknownignorable SKIPME}"
        rb"{\pict\bin8 " + b"{\x00\x01\x02\x03\x04}}" + rb" DEADBEEF}"
        rb"{\object{\objdata CAFE}}"
        rb"{\field{\*\fldinst{HYPERLINK \"https://example.com\"}}{\fldrslt{Visible Link}}}"
        rb" \bin5 " + b"}xyz{" + rb"AfterBin\par"
        # Signed negative 16-bit \u, surrogate pair, lone surrogate -> U+FFFD, \uc0 and \uc2.
        rb"\uc1\u20013?\u-10179?\u-8704?\u55357?\uc0\u25991\uc2\u26412\'d6\'d0\par "
        # Control symbols and typography words.
        rb"a\\b\{c\}d\~e\-f\_g\tab h\emdash i\endash j\lquote k\rquote"
        rb"\ldblquote l\rdblquote m\bullet n\line o\page p\sect q\row r\cell s"
        rb"}"
    )
    doc = parse_bytes(rtf, kind="rtf")
    texts = [b.text for b in doc.blocks]
    joined = "\n".join(texts)
    assert "Secret Title" not in joined
    assert "SKIPME" not in joined
    assert "DEADBEEF" not in joined
    assert "CAFE" not in joined
    assert "HYPERLINK" not in joined
    assert "Visible Link AfterBin" in texts
    assert "中😀\ufffd文本" in texts
    assert "a\\b{c}d ef-g h\u2014i\u2013j\u2018k\u2019\u201cl\u201dm\u2022n" in texts
    assert texts[-4:] == ["o", "p", "q", "r s"]


def test_rtf_nested_groups_linear_performance() -> None:
    flat_payload = (b"{\\field{\\*\\fldinst{x}}}" * 10_000) + b"x"
    flat_rtf = b"{\\rtf1\\ansi " + flat_payload + b"}"
    t0 = time.perf_counter()
    blocks = parse_rtf_blocks(flat_rtf, ParseOptions())
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.0
    assert [b.text for b in blocks] == ["x"]

    deep_payload = (b"{\\field{\\*\\fldinst{" * 10_000) + b"x"
    deep_rtf = b"{\\rtf1\\ansi " + deep_payload + b" visible"
    t1 = time.perf_counter()
    with pytest.raises(ParseError) as exc:
        parse_rtf_blocks(deep_rtf, ParseOptions())
    assert time.perf_counter() - t1 < 0.5
    assert exc.value.code == ErrorCode.CORRUPT_DOCUMENT


# ---------------------------------------------------------------------------
# HTML: U-P1-18..21, U-P2-05..08, U-P3-03
# ---------------------------------------------------------------------------


def test_html_unclosed_table_tags_and_nested_table_isolation() -> None:
    unclosed = "<table><tr><td>a<td>b<tr><td>c<td>d</table>"
    blocks = parse_html_blocks(unclosed)
    assert len(blocks) == 1
    assert blocks[0].rows is not None
    assert [row.cells for row in blocks[0].rows] == [("a", "b"), ("c", "d")]

    # Real nested <table> still stays isolated as 1 cell in the outer table.
    nested = (
        "<table>"
        "<tr><th>k</th><th>v</th></tr>"
        "<tr><td>outer</td><td><table><tr><td>inner</td></tr></table></td></tr>"
        "<tr><td>k2</td><td>v2</td></tr>"
        "</table>"
    )
    nested_blocks = parse_html_blocks(nested)
    assert len(nested_blocks) == 1
    assert nested_blocks[0].rows is not None
    assert [row.cells for row in nested_blocks[0].rows] == [
        ("k", "v"),
        ("outer", "inner"),
        ("k2", "v2"),
    ]


def test_html_decode_bom_comment_script_style_and_safe_encodings() -> None:
    opts = ParseOptions()

    # BOM wins over conflicting <meta charset>.
    utf16_doc = (
        '<meta charset="latin-1"><p>Hello BOM</p>'.encode("utf-16")
    )
    text, enc = decode_html(utf16_doc, opts)
    assert enc == "utf-16"
    assert "Hello BOM" in text

    utf32_doc = '<meta charset="latin-1"><p>Hello 32</p>'.encode("utf-32")
    text32, enc32 = decode_html(utf32_doc, opts)
    assert enc32 == "utf-32"
    assert "Hello 32" in text32

    utf8_bom = codecs.BOM_UTF8 + b'<meta charset="gb18030"><p>caf\xc3\xa9</p>'
    text8, enc8 = decode_html(utf8_bom, opts)
    assert enc8 == "utf-8-sig"
    assert "café" in text8

    # Comment, <script>, and <style> decoy charsets are ignored.
    decoy = (
        b'<!-- <meta charset="utf-16"> -->'
        b'<script>var x = "<meta charset=latin-1>";</script>'
        b'<style>/* <?xml encoding="utf-16"?> */</style>'
        b'<meta http-equiv="Content-Type" content="text/html; charset=gb18030">'
        + "<p>中文</p>".encode("gb18030")
    )
    dec_text, dec_enc = decode_html(decoy, opts)
    assert dec_enc.lower() == "gb18030"
    assert "中文" in dec_text

    # Bogus utf-16 declaration without matching BOM is ignored.
    bogus_u16 = b'<meta charset="utf-16"><p>ASCII OK</p>'
    u16_text, u16_enc = decode_html(bogus_u16, opts)
    assert "ASCII OK" in u16_text
    assert u16_enc != "utf-16"

    # Unsafe Python codec (unicode_escape) is rejected.
    unsafe = b'<meta charset="unicode_escape"><p>\\u4e2d</p>'
    safe_text, safe_enc = decode_html(unsafe, opts)
    assert "\\u4e2d" in safe_text
    assert safe_enc != "unicode_escape"

    # Charset-less Western cp1252 fallback.
    cafe_text, cafe_enc = decode_html(b"<p>caf\xe9</p>", opts)
    assert cafe_enc == "cp1252"
    assert "café" in cafe_text

    euro_text, euro_enc = decode_html(b"<p>\x8050 \x93ok\x94</p>", opts)
    assert euro_enc == "cp1252"
    assert "€50 “ok”" in euro_text


def test_html_unclosed_head_svg_title_xhtml_ns_pre_br_caption_spans_and_warnings() -> None:
    # U-P1-21: unclosed <head> preserves body nodes after <title>.
    unclosed_head = (
        "<head><title>Doc Title</title><p>Lead</p><h1>Heading One</h1><p>Body copy</p>"
    )
    uh_blocks = parse_html_blocks(unclosed_head)
    assert [b.text for b in uh_blocks] == ["Lead", "Heading One", "Body copy"]
    assert uh_blocks[0].heading == "Doc Title"
    assert uh_blocks[1].heading == "Heading One"

    # U-P2-05: <svg><title> cannot hijack document title; U-P3-03: <body><title> not duplicated.
    svg_html = (
        "<html><body><svg><title>Icon Title</title></svg>"
        "<title>Body Title</title><p>Main text</p></body></html>"
    )
    svg_blocks = parse_html_blocks(svg_html)
    assert [b.text for b in svg_blocks] == ["Main text"]
    assert svg_blocks[0].heading == "Body Title"

    head_and_svg = (
        "<html><head><title>Real Head Title</title></head>"
        "<body><svg><title>SVG Name</title></svg><p>Paragraph</p></body></html>"
    )
    hs_blocks = parse_html_blocks(head_and_svg)
    assert hs_blocks[0].heading == "Real Head Title"

    # U-P2-06: XHTML namespace prefix stripping.
    xhtml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<xhtml:html xmlns:xhtml="http://www.w3.org/1999/xhtml">'
        "<xhtml:head><xhtml:title>NS Title</xhtml:title></xhtml:head>"
        "<xhtml:body><xhtml:h1>NS Heading</xhtml:h1>"
        "<xhtml:p>NS Body</xhtml:p>"
        "<xhtml:table><xhtml:tr><xhtml:td>C1</xhtml:td><xhtml:td>C2</xhtml:td></xhtml:tr>"
        "</xhtml:table></xhtml:body></xhtml:html>"
    )
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ns_blocks = parse_html_blocks(xhtml)
    assert not any("XMLParsedAsHTMLWarning" in type(w.message).__name__ for w in caught)
    assert [b.text for b in ns_blocks[:2]] == ["NS Heading", "NS Body"]
    assert ns_blocks[2].locator.kind == LocatorKind.HTML_TABLE
    assert ns_blocks[2].rows is not None
    assert ns_blocks[2].rows[0].cells == ("C1", "C2")

    # U-P2-07: <br> inside <pre> emits newline.
    pre_blocks = parse_html_blocks("<pre>line1<br>line2<br/>line3</pre>")
    assert [b.text for b in pre_blocks] == ["line1\nline2\nline3"]

    # U-P2-08: <caption>, thead -> tbody -> tfoot ordering, bounded colspan/rowspan.
    tbl_html = (
        "<table>"
        "<caption>Summary Table</caption>"
        "<tfoot><tr><td>Foot</td><td>Total</td></tr></tfoot>"
        "<tbody>"
        '<tr><td rowspan="2">Grp</td><td>r1</td></tr>'
        "<tr><td>r2</td></tr>"
        "</tbody>"
        '<thead><tr><th colspan="2">Hdr</th></tr></thead>'
        "</table>"
    )
    tbl_blocks = parse_html_blocks(tbl_html)
    assert len(tbl_blocks) == 1
    assert tbl_blocks[0].heading == "Summary Table"
    assert tbl_blocks[0].rows is not None
    assert [row.cells for row in tbl_blocks[0].rows] == [
        ("Hdr", "Hdr"),
        ("Grp", "r1"),
        ("Grp", "r2"),
        ("Foot", "Total"),
    ]

    # Huge colspan/rowspan is bounded safely.
    huge_span = '<table><tr><td colspan="100000" rowspan="100000">X</td></tr></table>'
    huge_blocks = parse_html_blocks(huge_span)
    assert huge_blocks[0].rows is not None
    assert len(huge_blocks[0].rows[0].cells) <= 64

    # U-P3-03: <textarea> and <iframe> don't glue adjacent words.
    form_blocks = parse_html_blocks(
        "<p>before<textarea>mid</textarea>after</p><p>left<iframe>frame</iframe>right</p>"
    )
    assert [b.text for b in form_blocks] == ["before mid after", "left frame right"]


# ---------------------------------------------------------------------------
# MHTML: U-P1-17, U-P2-21, U-P2-22, U-P3-10
# ---------------------------------------------------------------------------


def test_mhtml_start_cid_location_nested_multipart_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # U-P1-17: case-insensitive cid: stripping on start=.
    mht_cid = (
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/related; boundary="B"; start="cid:MAIN-DOC"\r\n\r\n'
        b"--B\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"Content-ID: <iframe-ad>\r\n\r\n"
        b"<p>Wrong iframe</p>\r\n"
        b"--B\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"Content-ID: <main-doc>\r\n\r\n"
        b"<p>Right main</p>\r\n"
        b"--B--\r\n"
    )
    doc_cid = parse_bytes(mht_cid, kind="mhtml")
    assert [b.text for b in doc_cid.blocks] == ["Right main"]

    # U-P1-17: Snapshot-Content-Location beats earlier iframe part when start= absent.
    mht_loc = (
        b"MIME-Version: 1.0\r\n"
        b"Snapshot-Content-Location: https://example.com/guide\r\n"
        b'Content-Type: multipart/related; boundary="B"\r\n\r\n'
        b"--B\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"Content-Location: https://ads.example.com/frame.html\r\n\r\n"
        b"<p>Ad frame</p>\r\n"
        b"--B\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"Content-Location: https://example.com/guide\r\n\r\n"
        b"<p>Guide body</p>\r\n"
        b"--B--\r\n"
    )
    doc_loc = parse_bytes(mht_loc, kind="mhtml")
    assert [b.text for b in doc_loc.blocks] == ["Guide body"]

    # U-P1-17: nested multipart/related honors inner start=.
    mht_nested = (
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="OUT"\r\n\r\n'
        b"--OUT\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<p>Outer iframe</p>\r\n"
        b"--OUT\r\n"
        b'Content-Type: multipart/related; boundary="IN"; start="<inner-root>"\r\n\r\n'
        b"--IN\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<p>Inner decoy</p>\r\n"
        b"--IN\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"Content-ID: <inner-root>\r\n\r\n"
        b"<p>Inner primary</p>\r\n"
        b"--IN--\r\n"
        b"--OUT--\r\n"
    )
    doc_nested = parse_bytes(mht_nested, kind="mhtml")
    assert [b.text for b in doc_nested.blocks] == ["Inner primary"]

    # U-P2-21: plain text containing only From: or Subject: is rejected as non-MHTML.
    for fake in (b"From: Alice\r\nHello world\r\n", b"Subject: Notes\r\nJust text\r\n"):
        with pytest.raises(ParseError) as exc:
            parse_bytes(fake, kind="mhtml")
        assert exc.value.code == ErrorCode.CORRUPT_DOCUMENT

    # U-P2-21: plain-text paragraph splitting handles whitespace-only blank lines.
    mht_plain = (
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Para one\r\n   \t \r\nPara two\r\n"
    )
    plain_doc = parse_bytes(mht_plain, kind="mht")
    assert [b.text for b in plain_doc.blocks] == ["Para one", "Para two"]

    # U-P2-22: invalid base64 payload raises CORRUPT_DOCUMENT instead of leaking raw bytes.
    bad_b64 = (
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        b"!!!NOT_BASE64!!!\r\n"
    )
    with pytest.raises(ParseError) as b64_exc:
        parse_bytes(bad_b64, kind="mhtml")
    assert b64_exc.value.code == ErrorCode.CORRUPT_DOCUMENT

    valid_b64 = base64.b64encode(b"<p>OK</p>").decode("ascii")
    good_mht = (
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\n"
        f"{valid_b64}\r\n"
    ).encode()
    assert [b.text for b in parse_bytes(good_mht, kind="mhtml").blocks] == ["OK"]

    # U-P3-10: unexpected exceptions during header/payload inspection map to CORRUPT_DOCUMENT.
    orig_get_payload = Message.get_payload

    def boom(self: Message, *args, **kwargs):
        if kwargs.get("decode"):
            raise RuntimeError("boom")
        return orig_get_payload(self, *args, **kwargs)

    monkeypatch.setattr(Message, "get_payload", boom)
    with pytest.raises(ParseError) as wrap_exc:
        MhtmlParser().parse(good_mht, ParseOptions())
    assert wrap_exc.value.code == ErrorCode.CORRUPT_DOCUMENT


# ---------------------------------------------------------------------------
# Text / Markdown: U-P1-25, U-P2-13, U-P3-04, U-P3-05
# ---------------------------------------------------------------------------


def test_text_markdown_fences_atx_kind_normalization_and_binary_rejection() -> None:
    # U-P1-25: inline backtick span with ``` inside info string does NOT open a fence.
    inline_md = "```foo``` is inline\n\n# Real Heading\n\nBody text\n"
    doc = parse_bytes(inline_md.encode(), kind="md")
    assert [b.text for b in doc.blocks] == ["```foo``` is inline", "# Real Heading", "Body text"]
    assert doc.blocks[2].heading == "Real Heading"

    # U-P2-13: 4-space indented `# comment` is NOT promoted to an ATX heading.
    atx_md = "# Top\n\n    # indented comment\n\n   ## Indented 3 spaces\n"
    atx_doc = parse_bytes(atx_md.encode(), kind="md")
    assert atx_doc.blocks[0].heading == "Top"
    assert atx_doc.blocks[1].heading == "Top"
    assert atx_doc.blocks[2].heading == "Indented 3 spaces"

    # U-P3-04: kind normalization in TextParser.parse.
    tp = TextParser()
    assert tp.parse(b"# H\n", ParseOptions(), kind=".MARKDOWN").format == "md"
    assert tp.parse(b"# H\n", ParseOptions(), kind=".MD").reading_format == "markdown"
    assert tp.parse(b"# H\n", ParseOptions(), kind=".TEXT").format == "txt"
    assert tp.parse(b"# H\n", ParseOptions(), kind=".TXT").reading_format == "text"

    # U-P3-05: reject NUL bytes and excessive C0 controls after decoding (UTF-16/32 stay valid).
    utf16_ok = "合法文本\n".encode("utf-16")
    assert decode_text(utf16_ok, ParseOptions())[1] == "utf-16"
    utf32_ok = "合法文本32\n".encode("utf-32")
    assert decode_text(utf32_ok, ParseOptions())[1] == "utf-32"

    for binary in (b"abc\x00def", b"\x01\x02\x03\x04\x05hello"):
        with pytest.raises(ParseError) as bin_exc:
            decode_text(binary, ParseOptions())
        assert bin_exc.value.code == ErrorCode.CORRUPT_DOCUMENT


# ---------------------------------------------------------------------------
# RST: U-P2-23
# ---------------------------------------------------------------------------


def test_rst_east_asian_width_short_headings_exclusions_tabs_and_escaped_colons() -> None:
    # 1. East Asian width matching: 4-char underline under 8-col CJK title is NOT a heading.
    short_cjk = "中文标题\n====\n\n正文\n".encode()
    doc_short_cjk = parse_bytes(short_cjk, kind="rst")
    assert all(b.heading is None for b in doc_short_cjk.blocks)

    # Exact width CJK heading matches (4 cols == 4 '=').
    exact_cjk = "简介\n====\n\n内容\n".encode()
    doc_exact_cjk = parse_bytes(exact_cjk, kind="rst")
    assert doc_exact_cjk.blocks[-1].heading == "简介"

    # 2. Valid 1-2 char ASCII headings accepted.
    short_ascii = b"A\n-\n\nHi\n==\n\nEnd\n"
    doc_short_ascii = parse_bytes(short_ascii, kind="rst")
    assert doc_short_ascii.blocks[0].heading == "A"
    assert doc_short_ascii.blocks[1].heading == "Hi"
    assert doc_short_ascii.blocks[2].heading == "Hi"

    # 3. Single-column simple tables, YAML frontmatter ---, doctest >>>, docstrings """ excluded.
    simple_table = b"=====\nCol\n=====\nVal\n=====\n\nAfter\n"
    assert all(b.heading is None for b in parse_bytes(simple_table, kind="rst").blocks)

    yaml_fm = b"---\ntitle: Doc\n---\n\nBody\n"
    assert all(b.heading is None for b in parse_bytes(yaml_fm, kind="rst").blocks)

    yaml_short = b"---\na:b\n---\n\nBody\n"
    assert all(b.heading is None for b in parse_bytes(yaml_short, kind="rst").blocks)

    doctest = b">>>\nprint(1)\n>>>\n\nfoo\n>>>\n\nBody\n"
    assert all(b.heading is None for b in parse_bytes(doctest, kind="rst").blocks)

    docstring = b'"""\nDoc\n"""\n\nTitle\n"""\n\nBody\n'
    assert all(b.heading is None for b in parse_bytes(docstring, kind="rst").blocks)

    # 4. expandtabs(8): 4-space parent vs single-tab child (indent 8 > 4 -> literal block).
    tab_rst = b"    Example::\n\n\tline1\n\n\tline2\n\n    sibling\n"
    tab_doc = parse_bytes(tab_rst, kind="rst")
    assert [b.text for b in tab_doc.blocks] == [
        "    Example::",
        "\tline1\n\n\tline2",
        "    sibling",
    ]
    # 8-space parent vs single-tab child (indent 8 == 8 -> NOT a literal block).
    tab_eq = b"        Example::\n\n\tnot_deeper1\n\n\tnot_deeper2\n"
    tab_eq_doc = parse_bytes(tab_eq, kind="rst")
    assert [b.text for b in tab_eq_doc.blocks] == [
        "        Example::",
        "\tnot_deeper1",
        "\tnot_deeper2",
    ]

    # 5. Escaped \:: (odd backslashes) does NOT trigger literal block; \\:: (even) DOES.
    esc_odd = b"Not literal\\::\n\n    para1\n\n    para2\n"
    esc_odd_doc = parse_bytes(esc_odd, kind="rst")
    assert [b.text for b in esc_odd_doc.blocks] == [
        "Not literal\\::",
        "    para1",
        "    para2",
    ]

    esc_even = b"Is literal\\\\::\n\n    code1\n\n    code2\n"
    esc_even_doc = parse_bytes(esc_even, kind="rst")
    assert [b.text for b in esc_even_doc.blocks] == [
        "Is literal\\\\::",
        "    code1\n\n    code2",
    ]


# ---------------------------------------------------------------------------
# Phase 4 residual re-review regression tests
# ---------------------------------------------------------------------------


def test_rtf_huge_param_and_unicode_out_of_range_bounds() -> None:
    huge = b"9" * 5000
    rtf_huge = (
        b"{\\rtf1\\ansi"
        b"\\ansicpg" + huge + b" "
        b"\\uc" + huge + b" "
        b"\\bin" + huge + b" "
        b"\\u" + huge + b" "
        b"Safe text\\par}"
    )
    assert [b.text for b in parse_bytes(rtf_huge, kind="rtf").blocks] == ["Safe text"]

    # Out-of-range \u values (< -32768 or > 65535) emit U+FFFD; -32768..65535 stay valid.
    rtf_u = rb"{\rtf1\ansi\uc0\u-32769\u-50000\u65536\u128512\u-32768\u-10179\u-8704}"
    assert [b.text for b in parse_bytes(rtf_u, kind="rtf").blocks] == [
        "\ufffd\ufffd\ufffd\ufffd\u8000😀"
    ]


def test_html_script_comment_charset_cp1252_punct_and_tbody_rowspan_isolation() -> None:
    opts = ParseOptions()

    # 1. '<!--' inside <script> must not mask real <meta charset> after </script>.
    script_comment = (
        b'<script>var s = "<!--";</script>'
        b'<meta charset="gb18030">'
        + "<p>中文</p>".encode("gb18030")
    )
    sc_text, sc_enc = decode_html(script_comment, opts)
    assert sc_enc.lower() == "gb18030"
    assert "中文" in sc_text

    # Comment containing '<script>' must likewise not mask real <meta charset>.
    comment_script = (
        b'<!-- <script> -->'
        b'<meta charset="gb18030">'
        + "<p>标题</p>".encode("gb18030")
    )
    cs_text, cs_enc = decode_html(comment_script, opts)
    assert cs_enc.lower() == "gb18030"
    assert "标题" in cs_text

    # 2. Bare CP1252 smart punctuation must not be mis-decoded as GB18030.
    dont_text, dont_enc = decode_html(b"<p>don\x92t</p>", opts)
    assert dont_enc == "cp1252"
    assert dont_text == "<p>don’t</p>"

    quote_text, quote_enc = decode_html(b"<p>\x93ok\x94\x85</p>", opts)
    assert quote_enc == "cp1252"
    assert quote_text == "<p>“ok”…</p>"

    # Real GBK Chinese HTML without <meta charset> still decodes as gb18030.
    cn_text, cn_enc = decode_html(b"<p>\xc4\xe3\xba\xc3</p>", opts)
    assert cn_enc.lower() == "gb18030"
    assert cn_text == "<p>你好</p>"

    # 3. rowspan must not bleed across separate <tbody> row-groups.
    multi_tbody = (
        "<table>"
        '<tbody><tr><td rowspan="2">GrpA</td><td>a1</td></tr></tbody>'
        "<tbody><tr><td>b1</td><td>b2</td></tr></tbody>"
        "</table>"
    )
    tbl_blocks = parse_html_blocks(multi_tbody)
    assert len(tbl_blocks) == 1
    assert tbl_blocks[0].rows is not None
    assert [row.cells for row in tbl_blocks[0].rows] == [
        ("GrpA", "a1"),
        ("b1", "b2"),
    ]


def test_rst_doctest_prompts_and_long_quote_or_dot_adornments_not_headings() -> None:
    samples = [
        b">>> x = 1\n=========\n\nBody\n",
        b"... y = 2\n---------\n\nBody\n",
        b"=========\n>>> x = 1\n=========\n\nBody\n",
        b'""""\nDoc\n""""\n\nBody\n',
        b"''''\nDoc\n''''\n\nBody\n",
        b"....\nDoc\n....\n\nBody\n",
        b'Title\n"""""\n\nBody\n',
        b"Title\n'''''\n\nBody\n",
        b"Title\n.....\n\nBody\n",
    ]
    for sample in samples:
        doc = parse_bytes(sample, kind="rst")
        assert all(b.heading is None for b in doc.blocks), (sample, doc.blocks)

