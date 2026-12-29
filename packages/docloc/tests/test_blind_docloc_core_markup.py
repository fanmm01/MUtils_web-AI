"""1-to-1 regression tests for blind review findings in docloc core, markup, RTF, and release."""

from __future__ import annotations

import codecs
import hashlib
import importlib.util
import io
import subprocess
import tarfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from docloc import (
    Chunk,
    ChunkOptions,
    ErrorCode,
    Locator,
    LocatorKind,
    ParsedBlock,
    ParsedDocument,
    ParseError,
    ParseOptions,
    ProvenanceError,
    TableRow,
    build_reading_projection,
    chunk_document,
    locate_chunk_in_projection,
    parse_bytes,
    verify_locator,
)
from docloc.parsers.html import decode_html
from docloc.parsers.rtf import parse_rtf_blocks


def _make_chunk(
    text: str,
    locator: Locator,
    *,
    block_index: int = 0,
    ordinal: int = 0,
) -> Chunk:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return Chunk(
        chunk_id=f"c-{ordinal}",
        ordinal=ordinal,
        text=text,
        content_hash=digest,
        locator=locator,
        block_index=block_index,
    )


# ---------------------------------------------------------------------------
# B-P0-15: HTML O(N) block-ancestor precomputation (no O(D^2) traversal)
# ---------------------------------------------------------------------------


def test_b_p0_15_html_deep_inline_nesting_finishes_in_linear_time() -> None:
    # Warm up BeautifulSoup import outside the timing window.
    assert [b.text for b in parse_bytes(b"<p>warmup</p>", kind="html").blocks] == ["warmup"]

    deep_span = (b"<span>" * 2000) + b"<p>hi</p>" + (b"</span>" * 2000)
    t0 = time.perf_counter()
    doc = parse_bytes(deep_span, kind="html")
    elapsed = time.perf_counter() - t0
    assert [b.text for b in doc.blocks] == ["hi"]
    assert elapsed < 0.2, f"expected linear time (< 200 ms), took {elapsed * 1000:.1f} ms"

    deep_div = (b"<div>" * 2000) + b"<p>nested</p>" + (b"</div>" * 2000)
    t1 = time.perf_counter()
    div_doc = parse_bytes(deep_div, kind="html")
    div_elapsed = time.perf_counter() - t1
    assert [b.text for b in div_doc.blocks] == ["nested"]
    assert div_elapsed < 0.2, f"expected linear time (< 200 ms), took {div_elapsed * 1000:.1f} ms"

    pure_inline = (b"<span>" * 2000) + b"leaf" + (b"</span>" * 2000)
    assert [b.text for b in parse_bytes(pure_inline, kind="html").blocks] == ["leaf"]


# ---------------------------------------------------------------------------
# B-P2-03: decode_html rejects binary/NUL content on EVERY return path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        "<p>hi\x00</p>".encode("utf-16"),
        "<p>hi\x00</p>".encode("utf-32"),
        codecs.BOM_UTF8 + b"<p>hi\x00</p>",
        b'<meta charset="utf-8"><p>hi\x00</p>',
        b'<meta charset="gb18030"><p>hi\x00</p>',
        b'<?xml version="1.0" encoding="utf-8"?><p>hi\x00</p>',
        b"<p>caf\xe9\x00</p>",  # fails UTF-8 & GB18030 -> cp1252 fallback
        b"<p>don\x92t" + (b"\x01" * 20) + b"</p>",  # smart-punct cp1252 override with C0 noise
    ],
)
def test_b_p2_03_decode_html_rejects_binary_on_all_paths(payload: bytes) -> None:
    with pytest.raises(ParseError) as exc:
        decode_html(payload, ParseOptions())
    assert exc.value.code == ErrorCode.CORRUPT_DOCUMENT


# ---------------------------------------------------------------------------
# B-P1-03: RTF CJK DBCS ASCII-range trail bytes & group nesting depth limit
# ---------------------------------------------------------------------------


def test_b_p1_03_rtf_cjk_dbcs_ascii_trail_bytes_and_escaped_trails() -> None:
    # Big5 / CP950: trail bytes in 0x40..0x7E including escaped \\, \{, \} and raw bytes.
    big5_cases = [
        (rb"{\rtf1\ansicpg950 \'a4H}", "人"),
        (rb"{\rtf1\ansicpg950 \'a5\\}", "功"),
        (rb"{\rtf1\ansicpg950 \'a4\{}", "廾"),
        (rb"{\rtf1\ansicpg950 \'a4\}}", "弓"),
        (b"{\\rtf1\\ansicpg950 \xa5x\xa5_}", "台北"),
    ]
    for raw, expected in big5_cases:
        doc = parse_bytes(raw, kind="rtf")
        assert [b.text for b in doc.blocks] == [expected], raw

    # Shift-JIS / CP932: '学' = 0x8A 0x77 ('w')
    sjis = parse_bytes(rb"{\rtf1\ansicpg932 \'8aw}", kind="rtf")
    assert [b.text for b in sjis.blocks] == ["学"]

    # GBK / CP936: '丂' = 0x81 0x40 ('@')
    gbk = parse_bytes(rb"{\rtf1\ansicpg936 \'81@}", kind="rtf")
    assert [b.text for b in gbk.blocks] == ["丂"]

    # CP949: '갂' = 0x81 0x41 ('A')
    cp949 = parse_bytes(rb"{\rtf1\ansicpg949 \'81A}", kind="rtf")
    assert [b.text for b in cp949.blocks] == [b"\x81A".decode("cp949")]

    # Font table codepage switches with ASCII trail bytes in multiple fonts.
    multi_font = (
        rb"{\rtf1\ansi{\fonttbl"
        rb"{\f1\fcharset136 MingLiU;}"
        rb"{\f2\fcharset128 MS Gothic;}"
        rb"}{\f1 \'a4H\'a5\\}{\f2 \'8aw}}"
    )
    assert [b.text for b in parse_bytes(multi_font, kind="rtf").blocks] == ["人功学"]

    # DBCS lead byte split right across the 4096-byte incremental buffer boundary.
    boundary_rtf = b"{\\rtf1\\ansicpg950 " + (b"A" * 4095) + rb"\'a4H}"
    assert [b.text for b in parse_bytes(boundary_rtf, kind="rtf").blocks] == [
        ("A" * 4095) + "人"
    ]


def test_b_p1_03_rtf_group_nesting_depth_capped_at_4096() -> None:
    # Exact 4,096 nested groups succeed.
    at_limit = b"{\\rtf1\\ansi " + (b"{" * 4095) + b"ok" + (b"}" * 4096)
    assert [b.text for b in parse_rtf_blocks(at_limit, ParseOptions())] == ["ok"]

    # 4,097 nested groups raise CORRUPT_DOCUMENT.
    over_limit = b"{\\rtf1\\ansi " + (b"{" * 4096) + b"ok" + (b"}" * 4097)
    with pytest.raises(ParseError) as exc:
        parse_rtf_blocks(over_limit, ParseOptions())
    assert exc.value.code == ErrorCode.CORRUPT_DOCUMENT
    assert "nesting depth" in exc.value.message

    # 200 KB of '{' fails immediately without memory amplification.
    bomb = b"{\\rtf1" + (b"{" * 200_000)
    t0 = time.perf_counter()
    with pytest.raises(ParseError) as bomb_exc:
        parse_rtf_blocks(bomb, ParseOptions())
    elapsed = time.perf_counter() - t0
    assert bomb_exc.value.code == ErrorCode.CORRUPT_DOCUMENT
    assert elapsed < 0.5


# ---------------------------------------------------------------------------
# B-P2-02: CommonMark §4.5 closing code fence allows trailing tabs
# ---------------------------------------------------------------------------


def test_b_p2_02_markdown_closing_fence_allows_trailing_tabs() -> None:
    md_backtick = (
        b"# Intro\n\n"
        b"```python\n"
        b"x = 1\n"
        b"```\t\n\n"
        b"# After Backtick\n\n"
        b"Body after backtick.\n"
    )
    doc1 = parse_bytes(md_backtick, kind="md")
    assert [b.text for b in doc1.blocks] == [
        "# Intro",
        "```python\nx = 1\n```\t",
        "# After Backtick",
        "Body after backtick.",
    ]
    assert doc1.blocks[-1].heading == "After Backtick"

    md_tilde = (
        b"~~~\n"
        b"code\n"
        b"~~~ \t \n\n"
        b"## After Tilde\n\n"
        b"Body after tilde.\n"
    )
    doc2 = parse_bytes(md_tilde, kind="md")
    assert [b.text for b in doc2.blocks] == [
        "~~~\ncode\n~~~ \t ",
        "## After Tilde",
        "Body after tilde.",
    ]
    assert doc2.blocks[-1].heading == "After Tilde"


# ---------------------------------------------------------------------------
# B-P1-04: verify_locator rejects empty/whitespace text & non-line start/end_line
# ---------------------------------------------------------------------------


def test_b_p1_04_verify_locator_rejects_empty_and_whitespace_chunks() -> None:
    doc = parse_bytes(b"hello world\n", kind="txt")
    for bad_text in ("", "   ", "\t\n "):
        forged = _make_chunk(
            bad_text,
            Locator(kind=LocatorKind.TEXT_LINES, start_line=1, end_line=1),
        )
        with pytest.raises(ProvenanceError, match="empty or whitespace"):
            verify_locator(forged, doc)

    pdf_doc = ParsedDocument(
        blocks=[ParsedBlock(text="page text", locator=Locator(kind=LocatorKind.PDF_PAGE, page=1))],
        format="pdf",
    )
    forged_pdf = _make_chunk("", Locator(kind=LocatorKind.PDF_PAGE, page=1))
    with pytest.raises(ProvenanceError, match="empty or whitespace"):
        verify_locator(forged_pdf, pdf_doc)


@pytest.mark.parametrize(
    ("kind", "kwargs"),
    [
        (LocatorKind.PDF_PAGE, {"page": 1}),
        (LocatorKind.WORD_PARAGRAPH, {"paragraph": 0}),
        (LocatorKind.SLIDE_PAGE, {"page": 1}),
        (LocatorKind.HTML_BLOCK, {"paragraph": 0}),
        (LocatorKind.EPUB_SECTION, {"page": 1, "paragraph": 0}),
        (LocatorKind.HELP_TOPIC, {"page": 1, "paragraph": 0}),
    ],
)
def test_b_p1_04_verify_locator_rejects_fabricated_lines_on_non_line_kinds(
    kind: LocatorKind,
    kwargs: dict[str, Any],
) -> None:
    doc = ParsedDocument(
        blocks=[ParsedBlock(text="real body text", locator=Locator(kind=kind, **kwargs))],
    )
    chunk = chunk_document(doc, target_tokens=50, overlap_tokens=5)[0]
    assert verify_locator(chunk, doc) == chunk.locator

    for update in (
        {"start_line": 1},
        {"end_line": 1},
        {"start_line": 1, "end_line": 5},
    ):
        forged = replace(chunk, locator=replace(chunk.locator, **update))
        with pytest.raises(ProvenanceError, match="metadata"):
            verify_locator(forged, doc)


# ---------------------------------------------------------------------------
# B-P2-01: preview.py reading-text metadata, char_start/end, dedup, header-only tables
# ---------------------------------------------------------------------------


def test_b_p2_01_parser_reading_text_rejects_fabricated_locator_fields() -> None:
    md_doc = parse_bytes(b"# Real Heading\n\nTarget paragraph.\n", kind="md")
    md_chunk = chunk_document(md_doc, target_tokens=50, overlap_tokens=5)[1]
    md_proj = build_reading_projection(md_doc)
    assert md_proj.basis == "parser-reading-text"
    assert locate_chunk_in_projection(md_chunk, md_proj).status == "mapped"

    for update in (
        {"page": 1},
        {"sheet": "Sheet1"},
        {"table": 0},
        {"paragraph": 0},
        {"cell_range": "A1:B1"},
        {"heading": "Fabricated Heading"},
        {"heading": None},
        {"kind": LocatorKind.TEXT_LINES},
        {"kind": LocatorKind.PDF_PAGE, "page": 1},
    ):
        forged = replace(md_chunk, locator=replace(md_chunk.locator, **update))
        assert locate_chunk_in_projection(forged, md_proj).status == "unavailable", update

    # Plain text without headings also rejects fabricated heading (with or without start_line).
    txt_doc = parse_bytes(b"plain line\n", kind="txt")
    txt_proj = build_reading_projection(txt_doc)
    for loc in (
        Locator(kind=LocatorKind.TEXT_LINES, start_line=1, end_line=1, heading="Fake"),
        Locator(kind=LocatorKind.TEXT_LINES, heading="Fake"),
        Locator(kind=LocatorKind.TEXT_LINES, page=2),
        Locator(kind=LocatorKind.TEXT_LINES, sheet="S1"),
    ):
        forged_txt = _make_chunk("plain line", loc)
        assert locate_chunk_in_projection(forged_txt, txt_proj).status == "unavailable", loc


def test_b_p2_01_inline_dedup_and_char_offset_disambiguation() -> None:
    # 1-line block with repeated token maps uniquely to line (1, 1), not ambiguous.
    one_line_doc = ParsedDocument(
        blocks=[
            ParsedBlock(
                text="error retry error",
                locator=Locator(kind=LocatorKind.WORD_PARAGRAPH, paragraph=0),
            )
        ],
        format="docx",
    )
    one_line_proj = build_reading_projection(one_line_doc)
    no_offset_chunk = _make_chunk(
        "error",
        Locator(kind=LocatorKind.WORD_PARAGRAPH, paragraph=0),
    )
    m_single = locate_chunk_in_projection(no_offset_chunk, one_line_proj)
    assert m_single.status == "mapped"
    assert m_single.ranges == ((1, 1),)

    # Also works in parser-reading-text when start_line is omitted.
    rt_doc = ParsedDocument(reading_text="error retry error", reading_format="text")
    rt_proj = build_reading_projection(rt_doc)
    rt_chunk = _make_chunk("error", Locator(kind=LocatorKind.TEXT_LINES))
    m_rt = locate_chunk_in_projection(rt_chunk, rt_proj)
    assert m_rt.status == "mapped"
    assert m_rt.ranges == ((1, 1),)

    # Multi-line joined-blocks block with repeated lines uses (char_start, char_end) to map.
    multi_doc = ParsedDocument(
        blocks=[
            ParsedBlock(
                text="error\nmiddle\nerror",
                locator=Locator(kind=LocatorKind.PDF_PAGE, page=1),
            )
        ],
        format="pdf",
    )
    multi_chunks = chunk_document(multi_doc, target_tokens=1, overlap_tokens=0)
    multi_proj = build_reading_projection(multi_doc)
    first_err, _, second_err = multi_chunks

    m1 = locate_chunk_in_projection(first_err, multi_proj)
    m2 = locate_chunk_in_projection(second_err, multi_proj)
    assert m1.status == "mapped" and m1.ranges == ((1, 1),)
    assert m2.status == "mapped" and m2.ranges == ((3, 3),)

    # Without char offsets, repeated lines across distinct line numbers remain ambiguous.
    no_off_multi = _make_chunk("error", Locator(kind=LocatorKind.PDF_PAGE, page=1))
    assert locate_chunk_in_projection(no_off_multi, multi_proj).status == "ambiguous"

    # Mismatched or incomplete char offsets are rejected.
    bad_off = replace(first_err, locator=replace(first_err.locator, char_start=6, char_end=11))
    assert locate_chunk_in_projection(bad_off, multi_proj).status == "unavailable"
    half_off = replace(first_err, locator=replace(first_err.locator, char_end=None))
    assert locate_chunk_in_projection(half_off, multi_proj).status == "unavailable"


def test_b_p2_01_header_only_table_chunks_rejected_when_table_has_data_rows() -> None:
    rows = (
        TableRow(row_number=1, cells=("k", "v")),
        TableRow(row_number=2, cells=("a", "1")),
    )
    table_text = "\n".join(r.text for r in rows)

    # WORD_TABLE (_locate_table_rows)
    word_doc = ParsedDocument(
        blocks=[
            ParsedBlock(
                text=table_text,
                locator=Locator(kind=LocatorKind.WORD_TABLE, table=0),
                rows=rows,
            )
        ],
        format="docx",
    )
    word_proj = build_reading_projection(word_doc)
    header_word = _make_chunk("k\tv", Locator(kind=LocatorKind.WORD_TABLE, table=0))
    assert locate_chunk_in_projection(header_word, word_proj).status == "unavailable"
    with pytest.raises(ProvenanceError):
        verify_locator(header_word, word_doc)

    # EXCEL_RANGE (_locate_excel_rows_by_range)
    excel_doc = ParsedDocument(
        blocks=[
            ParsedBlock(
                text=table_text,
                locator=Locator(
                    kind=LocatorKind.EXCEL_RANGE,
                    sheet="S1",
                    cell_range="A1:B2",
                ),
                rows=rows,
            )
        ],
        format="xlsx",
    )
    excel_proj = build_reading_projection(excel_doc)
    header_excel = _make_chunk(
        "k\tv",
        Locator(kind=LocatorKind.EXCEL_RANGE, sheet="S1", cell_range="A1:B1"),
    )
    assert locate_chunk_in_projection(header_excel, excel_proj).status == "unavailable"
    with pytest.raises(ProvenanceError):
        verify_locator(header_excel, excel_doc)

    # Genuine 1-row header-only tables still map cleanly in both modes.
    single_row = (TableRow(row_number=1, cells=("k", "v")),)
    single_word_doc = ParsedDocument(
        blocks=[
            ParsedBlock(
                text="k\tv",
                locator=Locator(kind=LocatorKind.WORD_TABLE, table=0),
                rows=single_row,
            )
        ],
        format="docx",
    )
    assert (
        locate_chunk_in_projection(header_word, build_reading_projection(single_word_doc)).ranges
        == ((1, 1),)
    )
    single_excel_doc = ParsedDocument(
        blocks=[
            ParsedBlock(
                text="k\tv",
                locator=Locator(
                    kind=LocatorKind.EXCEL_RANGE,
                    sheet="S1",
                    cell_range="A1:B1",
                ),
                rows=single_row,
            )
        ],
        format="xlsx",
    )
    assert (
        locate_chunk_in_projection(header_excel, build_reading_projection(single_excel_doc)).ranges
        == ((1, 1),)
    )


# ---------------------------------------------------------------------------
# B-P2-04: ParsedDocument.empty_pages minimum=1 & ChunkOptions min_word_ratio ValueError
# ---------------------------------------------------------------------------


def test_b_p2_04_models_validation_empty_pages_and_min_word_ratio() -> None:
    assert ParsedDocument.from_dict({"empty_pages": [1, 3]}).empty_pages == [1, 3]

    for bad_pages in ([0], [-5], [1, 0], ["0"], ["-2"], [True]):
        with pytest.raises(ValueError):
            ParsedDocument.from_dict({"empty_pages": bad_pages})

    with pytest.raises(ValueError):
        ParsedDocument(empty_pages=[0])
    with pytest.raises(ValueError):
        ParsedDocument(empty_pages=[-3])

    for bad_ratio in ("0.5", None, True, False, float("nan"), -0.1, 1.1):
        with pytest.raises(ValueError):
            ChunkOptions(min_word_ratio=bad_ratio)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# B-P3-01: verify_release sdist checks, sdist-venv install, and CI --no-project
# ---------------------------------------------------------------------------


def _load_verify_release() -> Any:
    pkg_root = Path(__file__).resolve().parents[1]
    script_path = pkg_root / "scripts" / "verify_release.py"
    spec = importlib.util.spec_from_file_location("docloc_verify_release_b_p3_01", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_b_p3_01_sdist_required_files_sdist_venv_and_ci_no_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_verify_release()

    def _make_tar(target: Path, names: list[str]) -> None:
        with tarfile.open(target, "w:gz") as tf:
            for name in names:
                raw = b"ok"
                info = tarfile.TarInfo(name=name)
                info.size = len(raw)
                tf.addfile(info, io.BytesIO(raw))

    required = [
        "docloc-0.3.0/pyproject.toml",
        "docloc-0.3.0/LICENSE",
        "docloc-0.3.0/README.md",
        "docloc-0.3.0/src/docloc/py.typed",
    ]
    complete = tmp_path / "complete.tar.gz"
    _make_tar(complete, required)
    mod._check_sdist_contents(complete)

    # Removing any one of pyproject.toml, LICENSE, README.md, src/docloc/py.typed fails.
    for idx, missing_entry in enumerate(required):
        subset = [name for i, name in enumerate(required) if i != idx]
        incomplete = tmp_path / f"missing_{idx}.tar.gz"
        _make_tar(incomplete, subset)
        with pytest.raises(SystemExit, match="sdist missing"):
            mod._check_sdist_contents(incomplete), missing_entry

    # Verify _verify_python_version installs and checks the sdist in an isolated sdist-venv.
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "pyproject.toml").write_text('[project]\nversion = "0.3.0"\n', encoding="utf-8")
    wheel = tmp_path / "docloc-0.3.0-py3-none-any.whl"
    wheel.write_bytes(b"")
    sdist = tmp_path / "docloc-0.3.0.tar.gz"
    sdist.write_bytes(b"")

    recorded_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> None:
        recorded_cmds.append(list(cmd))

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        recorded_cmds.append(list(cmd))
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="docloc 0.3.0\n", stderr="")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="错误码 ERR-404".encode(),
            stderr=b"",
        )

    monkeypatch.setattr(mod, "_run", fake_run)
    monkeypatch.setattr(mod.subprocess, "run", fake_subprocess_run)
    mod._verify_python_version(staging, wheel, sdist, "3.12")

    assert any(
        cmd[:2] == ["uv", "venv"] and "sdist-venv" in cmd[2] for cmd in recorded_cmds
    ), recorded_cmds
    assert any(
        cmd[:3] == ["uv", "pip", "install"] and str(sdist) in cmd for cmd in recorded_cmds
    ), recorded_cmds
    assert any(
        "sdist-venv" in cmd[0] and "--version" in cmd for cmd in recorded_cmds
    ), recorded_cmds

    # Verify .workflow/docloc-ci.yml passes --no-project to uv run.
    ci_yml = Path(__file__).resolve().parents[1] / ".workflow" / "docloc-ci.yml"
    ci_text = ci_yml.read_text(encoding="utf-8")
    assert "uv run --no-project --python 3.12 scripts/verify_release.py" in ci_text


# ---------------------------------------------------------------------------
# Wave 4B R-5: preview.py cross-block, _locate_pieces, and joined-blocks checks
# ---------------------------------------------------------------------------


def test_r5_preview_rejects_cross_block_pieces_and_joined_blocks_forged_locators() -> None:
    md_doc = parse_bytes(
        b"# Section One\n\nAlpha line.\n\nBeta line.\n\nGamma line.\n",
        kind="md",
    )
    md_proj = build_reading_projection(md_doc)
    assert md_proj.basis == "parser-reading-text"

    # (a) Cross-block span in parser-reading-text (covering_idx is None):
    #     must reject forged char_start/char_end and mismatched kind (with or without start_line).
    cross_text = "Alpha line.\n\nBeta line."
    assert (
        locate_chunk_in_projection(
            _make_chunk(
                cross_text,
                Locator(kind=LocatorKind.MARKDOWN_LINES, start_line=3, end_line=5),
            ),
            md_proj,
        ).status
        == "mapped"
    )
    for bad_cross_loc in (
        Locator(
            kind=LocatorKind.MARKDOWN_LINES,
            start_line=3,
            end_line=5,
            char_start=0,
            char_end=99,
        ),
        Locator(kind=LocatorKind.MARKDOWN_LINES, char_start=0, char_end=5),
        Locator(kind=LocatorKind.TEXT_LINES, start_line=3, end_line=5),
        Locator(kind=LocatorKind.TEXT_LINES),
    ):
        forged_cross = _make_chunk(cross_text, bad_cross_loc)
        assert locate_chunk_in_projection(forged_cross, md_proj).status == "unavailable", (
            bad_cross_loc
        )

    # (b) Multi-passage _locate_pieces on parser-reading-text:
    #     must reject end_line, char_start/char_end, heading, and mismatched kind.
    pieces_text = "Alpha line.\n\nGamma line."
    legit_pieces = _make_chunk(pieces_text, Locator(kind=LocatorKind.MARKDOWN_LINES))
    pieces_match = locate_chunk_in_projection(legit_pieces, md_proj)
    assert pieces_match.status == "mapped"
    assert pieces_match.ranges == ((3, 3), (7, 7))

    for bad_piece_loc in (
        Locator(kind=LocatorKind.MARKDOWN_LINES, end_line=999),
        Locator(kind=LocatorKind.MARKDOWN_LINES, char_start=0, char_end=10),
        Locator(kind=LocatorKind.MARKDOWN_LINES, char_start=0),
        Locator(kind=LocatorKind.MARKDOWN_LINES, heading="Section One"),
        Locator(kind=LocatorKind.MARKDOWN_LINES, heading="Forged Heading"),
        Locator(kind=LocatorKind.TEXT_LINES),
    ):
        forged_pieces = _make_chunk(pieces_text, bad_piece_loc)
        assert locate_chunk_in_projection(forged_pieces, md_proj).status == "unavailable", (
            bad_piece_loc
        )

    # (c) joined-blocks: reject start_line/end_line on non-lines and cell_range on non-tables.
    non_line_doc = ParsedDocument(
        blocks=[
            ParsedBlock(
                text="PDF body text",
                locator=Locator(kind=LocatorKind.PDF_PAGE, page=1),
            ),
            ParsedBlock(
                text="Word paragraph",
                locator=Locator(kind=LocatorKind.WORD_PARAGRAPH, paragraph=0),
            ),
            ParsedBlock(
                text="k\tv\na\t1",
                locator=Locator(kind=LocatorKind.WORD_TABLE, table=0),
                rows=(
                    TableRow(row_number=1, cells=("k", "v")),
                    TableRow(row_number=2, cells=("a", "1")),
                ),
            ),
        ],
        format="docx",
    )
    joined_proj = build_reading_projection(non_line_doc)
    assert joined_proj.basis == "joined-blocks"

    pdf_chunk = _make_chunk(
        "PDF body text", Locator(kind=LocatorKind.PDF_PAGE, page=1), block_index=0
    )
    assert locate_chunk_in_projection(pdf_chunk, joined_proj).status == "mapped"
    for update in (
        {"start_line": 1},
        {"end_line": 1},
        {"start_line": 1, "end_line": 2},
        {"cell_range": "A1:B2"},
    ):
        forged_pdf = replace(pdf_chunk, locator=replace(pdf_chunk.locator, **update))
        assert locate_chunk_in_projection(forged_pdf, joined_proj).status == "unavailable", update

    para_chunk = _make_chunk(
        "Word paragraph", Locator(kind=LocatorKind.WORD_PARAGRAPH, paragraph=0), block_index=1
    )
    assert locate_chunk_in_projection(para_chunk, joined_proj).status == "mapped"
    for update in ({"start_line": 1}, {"end_line": 5}, {"cell_range": "A1:A1"}):
        forged_para = replace(para_chunk, locator=replace(para_chunk.locator, **update))
        assert locate_chunk_in_projection(forged_para, joined_proj).status == "unavailable", update

    table_chunk = _make_chunk(
        "k\tv\na\t1", Locator(kind=LocatorKind.WORD_TABLE, table=0), block_index=2
    )
    assert locate_chunk_in_projection(table_chunk, joined_proj).status == "mapped"
    for update in (
        {"start_line": 1},
        {"end_line": 2},
        {"char_start": 0, "char_end": 7},
    ):
        forged_tbl = replace(table_chunk, locator=replace(table_chunk.locator, **update))
        assert locate_chunk_in_projection(forged_tbl, joined_proj).status == "unavailable", update


# ---------------------------------------------------------------------------
# Wave 4B N-1: MHTML rejects binary NUL/C0 payload when MIME charset= declared
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mhtml_bytes",
    [
        (
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: text/html; charset="utf-8"\r\n'
            b"\r\n"
            b"<html><body><p>hi\x00binary</p></body></html>"
        ),
        (
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: text/plain; charset="utf-8"\r\n'
            b"\r\n"
            b"plain\x00binary text"
        ),
        (
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: text/html; charset="utf-8"\r\n'
            b"Content-Transfer-Encoding: base64\r\n"
            b"\r\n"
            + b"PHA+aGkAYmluYXJ5PC9wPg==\r\n"  # base64("<p>hi\x00binary</p>")
        ),
        (
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: text/html; charset="utf-8"\r\n'
            b"\r\n"
            + b"<p>noise"
            + (b"\x01" * 20)
            + b"</p>"
        ),
        (
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: text/html; charset="utf-16"\r\n'
            b"\r\n"
            + "<p>hi\x00binary</p>".encode("utf-16")
        ),
    ],
)
def test_n1_mhtml_rejects_binary_nul_and_c0_when_mime_charset_declared(
    mhtml_bytes: bytes,
) -> None:
    with pytest.raises(ParseError) as exc:
        parse_bytes(mhtml_bytes, kind="mhtml", source_name="binary_part.mhtml")
    assert exc.value.code == ErrorCode.CORRUPT_DOCUMENT

    # Clean declared-charset MHTML continues to parse cleanly.
    clean_mhtml = (
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: text/html; charset="utf-8"\r\n'
        b"\r\n"
        b"<html><body><p>Clean MHTML content</p></body></html>"
    )
    doc = parse_bytes(clean_mhtml, kind="mhtml", source_name="clean.mhtml")
    assert [b.text for b in doc.blocks] == ["Clean MHTML content"]


def test_w4c_preview_joined_blocks_rejects_forged_line_numbers() -> None:
    doc = ParsedDocument(
        blocks=[
            ParsedBlock(
                text="alpha\nbeta",
                locator=Locator(kind=LocatorKind.TEXT_LINES, start_line=1, end_line=2),
            )
        ],
        source_name="joined.txt",
        format="txt",
        reading_text="",
    )
    projection = build_reading_projection(doc)
    assert projection.basis == "joined-blocks"

    # Real line numbers still map accurately.
    valid_chunk = Chunk(
        chunk_id="c-ok",
        text="alpha",
        content_hash="h1",
        ordinal=0,
        block_index=0,
        locator=Locator(kind=LocatorKind.TEXT_LINES, start_line=1, end_line=1),
    )
    ok = locate_chunk_in_projection(valid_chunk, projection)
    assert ok.status == "mapped"
    assert ok.ranges == ((1, 1),)

    # Forged start_line/end_line or mismatched end_line MUST be unavailable.
    for bad_loc in (
        Locator(kind=LocatorKind.TEXT_LINES, start_line=999, end_line=999),
        Locator(kind=LocatorKind.TEXT_LINES, end_line=999),
        Locator(kind=LocatorKind.TEXT_LINES, start_line=2, end_line=2),
    ):
        forged = Chunk(
            chunk_id="c-bad",
            text="alpha",
            content_hash="h2",
            ordinal=0,
            block_index=0,
            locator=bad_loc,
        )
        res = locate_chunk_in_projection(forged, projection)
        assert res.status == "unavailable", bad_loc
