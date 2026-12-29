"""Cross-platform, CI-agnostic release verifier for docloc."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path, PurePosixPath

IGNORE_NAMES = {
    ".git",
    ".venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    "build",
    "dist",
    "*.egg-info",
}

EXPECTED_REQUIRED_DEPS = frozenset(
    {
        "beautifulsoup4",
        "olefile",
        "openpyxl",
        "pypdf",
        "python-docx",
        "python-pptx",
        "xlrd",
    }
)

FORBIDDEN_SDIST_NAMES = frozenset({"uv.lock", ".gitattributes", ".workflow"})
REQUIRED_SDIST_PATHS = (
    "pyproject.toml",
    "LICENSE",
    "README.md",
    "src/docloc/py.typed",
)

EXPECTED_EXTENSIONS = frozenset(
    {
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
)

_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)")
_LATEX_RE = re.compile(r"(?<!\\)\$(?!\$)[^$\n]+(?<!\\)\$")
_REQ_NAME_RE = re.compile(r"^Requires-Dist:\s*([A-Za-z0-9._-]+)")


def _run(cmd: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> None:
    print(f"+ {' '.join(cmd)}", flush=True)
    merged = os.environ.copy()
    if env:
        merged.update(env)
    result = subprocess.run(cmd, cwd=cwd, env=merged, check=False)
    if result.returncode != 0:
        raise SystemExit(f"command failed (rc={result.returncode}): {' '.join(cmd)}")


def _check_readme(readme: Path) -> None:
    text = readme.read_text(encoding="utf-8")
    in_fence = False
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for match in _MD_LINK_RE.finditer(line):
            target = match.group(1)
            if not target.startswith(("http://", "https://", "mailto:", "#")):
                raise SystemExit(
                    f"README.md:{lineno}: relative Markdown link disallowed on PyPI: {target}"
                )
        scrubbed = re.sub(r"`[^`]*`", "", line)
        if _LATEX_RE.search(scrubbed):
            raise SystemExit(f"README.md:{lineno}: raw $...$ LaTeX disallowed on PyPI")
    print("[ok] README.md PyPI safety checks passed", flush=True)


def _check_wheel_metadata(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as zf:
        names = zf.namelist()
        if not any(name.endswith("/py.typed") or name == "docloc/py.typed" for name in names):
            raise SystemExit(f"wheel missing py.typed: {wheel.name}")
        if not any("LICENSE" in name for name in names):
            raise SystemExit(f"wheel missing LICENSE file: {wheel.name}")
        meta_name = next(name for name in names if name.endswith(".dist-info/METADATA"))
        meta = zf.read(meta_name).decode("utf-8")

    unconditional_deps: set[str] = set()
    for line in meta.splitlines():
        if line.startswith("Classifier: License :: OSI Approved"):
            raise SystemExit(f"PEP 639 forbids legacy License classifier: {line}")
        if line.startswith("Requires-Dist:") and "; extra ==" not in line:
            match = _REQ_NAME_RE.match(line)
            if match:
                unconditional_deps.add(match.group(1).lower().replace("_", "-"))

    missing = EXPECTED_REQUIRED_DEPS - unconditional_deps
    unexpected = unconditional_deps - EXPECTED_REQUIRED_DEPS
    if missing or unexpected:
        raise SystemExit(
            f"wheel runtime dependencies mismatch: "
            f"missing={sorted(missing)} unexpected={sorted(unexpected)}"
        )
    print(
        f"[ok] wheel metadata verified ({len(unconditional_deps)} required deps, "
        f"py.typed, LICENSE): {wheel.name}",
        flush=True,
    )


def _check_sdist_contents(sdist: Path) -> None:
    with tarfile.open(sdist, "r:gz") as tf:
        names = tf.getnames()
    normalized_parts = [PurePosixPath(name).parts for name in names]
    for required in REQUIRED_SDIST_PATHS:
        req_parts = PurePosixPath(required).parts
        if not any(
            parts == req_parts or (len(parts) > 1 and parts[1:] == req_parts)
            for parts in normalized_parts
        ):
            raise SystemExit(f"sdist missing {required}: {sdist.name}")
    offenders = sorted(
        name
        for name in names
        if any(part in FORBIDDEN_SDIST_NAMES for part in PurePosixPath(name).parts)
    )
    if offenders:
        raise SystemExit(f"sdist contains forbidden files/directories: {offenders}")
    print(
        f"[ok] sdist contents verified ({len(names)} entries, "
        f"pyproject.toml, LICENSE, README.md, py.typed): {sdist.name}",
        flush=True,
    )


def _build_smoke_script(sample_md: Path, expected_version: str) -> str:
    return f"""\
import contextlib
import io
import json
import math
import struct
import zipfile
import docloc
from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from docloc.cli import main

_FREESECT = 0xFFFFFFFF
_ENDOFCHAIN = 0xFFFFFFFE
_FATSECT = 0xFFFFFFFD
_NOSTREAM = 0xFFFFFFFF


def _build_ole2(streams):
    sector_size = 512
    padded = []
    for name, payload in streams.items():
        orig_len = len(payload)
        stored = payload if len(payload) >= 4096 else payload + b"\\x00" * (4096 - len(payload))
        rem = len(stored) % sector_size
        if rem:
            stored += b"\\x00" * (sector_size - rem)
        padded.append((name, stored, orig_len))

    data_sectors = []
    stream_meta = []
    fat_entries = [_ENDOFCHAIN]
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
    fat_bytes = struct.pack(f"<{{len(fat_entries)}}I", *fat_entries)

    def dir_entry(name, obj_type, start_sec, size, *, right=_NOSTREAM, child=_NOSTREAM):
        utf16 = (name + "\\x00").encode("utf-16-le")
        raw_name = utf16.ljust(64, b"\\x00")
        return struct.pack(
            "<64sHBBIII16sIQQIIQ",
            raw_name, len(utf16), obj_type, 1, _NOSTREAM, right, child,
            b"\\x00" * 16, 0, 0, 0, start_sec, size, 0,
        )[:128]

    entries = [dir_entry("Root Entry", 5, _ENDOFCHAIN, 0, child=1 if stream_meta else _NOSTREAM)]
    for idx, (name, start_sec, orig_len) in enumerate(stream_meta, start=1):
        right = idx + 1 if idx < len(stream_meta) else _NOSTREAM
        entries.append(dir_entry(name, 2, start_sec, max(orig_len, 4096), right=right))
    while len(entries) < 4:
        entries.append(b"\\x00" * 128)
    difat = [fat_start + i for i in range(fat_sec_count)] + [_FREESECT] * (109 - fat_sec_count)
    header = struct.pack(
        "<8s16sHHHHHHIIIIIIIIII",
        b"\\xd0\\xcf\\x11\\xe0\\xa1\\xb1\\x1a\\xe1", b"\\x00" * 16,
        0x003E, 0x0003, 0xFFFE, 9, 6, 0, 0, 0,
        fat_sec_count, 0, 0, 0x1000, _ENDOFCHAIN, 0, _ENDOFCHAIN, 0,
    ) + struct.pack("<109I", *difat)
    return header + b"".join(entries) + b"".join(data_sectors) + fat_bytes


def _build_doc(text):
    wd = bytearray(0x400)
    struct.pack_into("<H", wd, 0x0000, 0xA5EC)
    struct.pack_into("<H", wd, 0x0002, 0x00C1)
    struct.pack_into("<H", wd, 0x000A, 0x0200)
    csw, cslw, cb_rg_fc_lcb = 14, 22, 93
    struct.pack_into("<H", wd, 0x0020, csw)
    cslw_pos = 0x0022 + 2 * csw
    struct.pack_into("<H", wd, cslw_pos, cslw)
    cb_pos = cslw_pos + 2 + 4 * cslw
    struct.pack_into("<H", wd, cb_pos, cb_rg_fc_lcb)
    encoded = text.encode("cp1252")
    fc_raw = (0x400 * 2) | 0x40000000
    wd.extend(encoded)
    struct.pack_into("<I", wd, cslw_pos + 2 + 3 * 4, len(text))
    plc = struct.pack("<2I", 0, len(text)) + struct.pack("<HIH", 0, fc_raw, 0)
    clx = struct.pack("<BI", 0x02, len(plc)) + plc
    tbl = b"\\x00" * 16 + clx
    struct.pack_into("<II", wd, cb_pos + 2 + 33 * 8, 16, len(clx))
    return _build_ole2({{"WordDocument": bytes(wd), "1Table": tbl}})


def _biff_rec(rec_id, payload):
    return struct.pack("<HH", rec_id, len(payload)) + payload


def _build_xls(sheet_name, cell_text):
    globals_bof = _biff_rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0005, 0, 0, 0, 0x0600))
    codepage = _biff_rec(0x0042, struct.pack("<H", 0x04B0))
    datemode = _biff_rec(0x0022, struct.pack("<H", 0))
    name_bytes = sheet_name.encode("utf-16-le")
    bs_prefix = struct.pack("<IBBBB", 0, 0, 0, len(sheet_name), 1) + name_bytes
    eof = _biff_rec(0x000A, b"")
    sheet_offset = len(globals_bof) + len(codepage) + len(datemode) + 4 + len(bs_prefix) + len(eof)
    boundsheet = _biff_rec(
        0x0085, struct.pack("<IBBBB", sheet_offset, 0, 0, len(sheet_name), 1) + name_bytes
    )
    u16 = cell_text.encode("utf-16-le")
    label = _biff_rec(0x0204, struct.pack("<HHHHB", 0, 0, 0, len(cell_text), 1) + u16)
    sheet_bof = _biff_rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0010, 0, 0, 0, 0x0600))
    workbook = (
        globals_bof + codepage + datemode + boundsheet + eof + sheet_bof + label + eof
    )
    return _build_ole2({{"Workbook": workbook}})


def _build_epub(title, body_text):
    buf = io.BytesIO()
    container = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    opf = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>{{title}}</dc:title></metadata>"
        '<manifest><item id="ch1" href="ch1.xhtml" '
        'media-type="application/xhtml+xml"/></manifest>'
        '<spine><itemref idref="ch1"/></spine></package>'
    )
    chapter = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        f"<h1>{{title}}</h1><p>{{body_text}}</p></body></html>"
    )
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("OEBPS/content.opf", opf)
        zf.writestr("OEBPS/ch1.xhtml", chapter)
    return buf.getvalue()


def _encint(value):
    if value == 0:
        return b"\\x00"
    parts = []
    while value > 0:
        parts.append(value & 0x7F)
        value >>= 7
    parts.reverse()
    return bytes(p | (0x80 if i < len(parts) - 1 else 0) for i, p in enumerate(parts))


def _build_chm(topic_path, html_bytes):
    name_bytes = topic_path.encode("utf-8")
    pmgl_body = (
        _encint(len(name_bytes))
        + name_bytes
        + _encint(0)
        + _encint(0)
        + _encint(len(html_bytes))
    )
    chunk_size = 4096
    free_space = chunk_size - 20 - len(pmgl_body)
    pmgl = (
        struct.pack("<4sIIii", b"PMGL", free_space, 0, -1, -1)
        + pmgl_body
        + (b"\\x00" * free_space)
    )
    itsp = struct.pack(
        "<4sIIIIIIiiiiII",
        b"ITSP", 1, 84, 10, chunk_size, 2, 1, -1, 0, 0, -1, 1, 0x0409,
    ) + (b"\\x00" * 32)
    dir_bytes = itsp + pmgl
    header_len = 96
    sec0_off = header_len
    sec0_len = 24
    dir_off = sec0_off + sec0_len
    dir_len = len(dir_bytes)
    content_off = dir_off + dir_len
    itsf = (
        struct.pack("<4sIIIII", b"ITSF", 3, header_len, 1, 0, 0x0409)
        + (b"\\x00" * 32)
        + struct.pack("<QQQQQ", sec0_off, sec0_len, dir_off, dir_len, content_off)
    )
    return itsf + (b"\\x00" * sec0_len) + dir_bytes + html_bytes


def _joined(doc):
    return "\\n".join(block.text for block in doc.blocks)


assert docloc.__version__ == {expected_version!r}
caps = {{c.kind: c for c in docloc.ParserRegistry().capabilities()}}
assert set(caps) == set({sorted(EXPECTED_EXTENSIONS)!r})
assert all(c.available for c in caps.values()), caps

# 1. beautifulsoup4 (html)
html_doc = docloc.parse_bytes(
    b"<html><body><h1>Title</h1><p>Hello BS4</p></body></html>", kind="html"
)
assert "Hello BS4" in _joined(html_doc)

# 2. python-docx (docx)
docx_obj = Document()
docx_obj.add_paragraph("Hello DOCX")
docx_buf = io.BytesIO()
docx_obj.save(docx_buf)
assert "Hello DOCX" in _joined(docloc.parse_bytes(docx_buf.getvalue(), kind="docx"))

# 3. openpyxl (xlsx)
wb = Workbook()
wb.active.append(["Hello XLSX"])
xlsx_buf = io.BytesIO()
wb.save(xlsx_buf)
assert "Hello XLSX" in _joined(docloc.parse_bytes(xlsx_buf.getvalue(), kind="xlsx"))

# 4. python-pptx (pptx)
prs = Presentation()
slide = prs.slides.add_slide(prs.slide_layouts[6])
slide.shapes.add_textbox(0, 0, 1000000, 500000).text_frame.text = "Hello PPTX"
pptx_buf = io.BytesIO()
prs.save(pptx_buf)
assert "Hello PPTX" in _joined(docloc.parse_bytes(pptx_buf.getvalue(), kind="pptx"))

# 5. pypdf (pdf)
writer = PdfWriter()
page = writer.add_blank_page(width=400, height=120)
font = DictionaryObject({{
    NameObject("/Type"): NameObject("/Font"),
    NameObject("/Subtype"): NameObject("/Type1"),
    NameObject("/BaseFont"): NameObject("/Helvetica"),
}})
page[NameObject("/Resources")] = DictionaryObject(
    {{NameObject("/Font"): DictionaryObject({{NameObject("/F1"): font}})}}
)
stream = DecodedStreamObject()
stream.set_data(b"BT /F1 18 Tf 20 60 Td (Hello PDF) Tj ET")
page[NameObject("/Contents")] = writer._add_object(stream)
pdf_buf = io.BytesIO()
writer.write(pdf_buf)
assert "Hello PDF" in _joined(docloc.parse_bytes(pdf_buf.getvalue(), kind="pdf"))

# 6. olefile (Word 97-2003 binary .doc)
doc_res = docloc.parse_bytes(_build_doc("Hello DOC"), kind="doc")
assert doc_res.format == "doc" and "Hello DOC" in _joined(doc_res)

# 7. xlrd (BIFF8 binary .xls)
xls_res = docloc.parse_bytes(_build_xls("S1", "Hello XLS"), kind="xls")
assert xls_res.format == "xls" and "Hello XLS" in _joined(xls_res)

# 8. epub
epub_res = docloc.parse_bytes(_build_epub("Guide", "Hello EPUB"), kind="epub")
assert epub_res.format == "epub" and "Hello EPUB" in _joined(epub_res)

# 9. chm (uncompressed ITSF v3 section-0 CHM)
chm_html = b"<html><body><h1>Help</h1><p>Hello CHM</p></body></html>"
chm_res = docloc.parse_bytes(_build_chm("/index.htm", chm_html), kind="chm")
assert chm_res.format == "chm" and "Hello CHM" in _joined(chm_res)

# 10. rtf
rtf_res = docloc.parse_bytes(b"{{\\\\rtf1\\\\ansi Hello RTF\\\\par}}", kind="rtf")
assert rtf_res.format == "rtf" and "Hello RTF" in _joined(rtf_res)

# 11. mhtml
mhtml_raw = (
    b"MIME-Version: 1.0\\r\\n"
    b"Content-Type: multipart/related; boundary=\\"B\\"\\r\\n\\r\\n"
    b"--B\\r\\n"
    b"Content-Type: text/html; charset=utf-8\\r\\n\\r\\n"
    b"<html><body><p>Hello MHTML</p></body></html>\\r\\n"
    b"--B--\\r\\n"
)
mhtml_res = docloc.parse_bytes(mhtml_raw, kind="mhtml")
assert mhtml_res.format == "mhtml" and "Hello MHTML" in _joined(mhtml_res)

# 12. rst
rst_res = docloc.parse_bytes(b"Title\\n=====\\n\\nHello RST\\n", kind="rst")
assert rst_res.format == "rst" and "Hello RST" in _joined(rst_res)

# 13. csv
csv_res = docloc.parse_bytes(b"name,value\\nitem,Hello CSV\\n", kind="csv")
assert csv_res.format == "csv" and "Hello CSV" in _joined(csv_res)

# 14. tsv
tsv_res = docloc.parse_bytes(b"name\\tvalue\\nitem\\tHello TSV\\n", kind="tsv")
assert tsv_res.format == "tsv" and "Hello TSV" in _joined(tsv_res)

buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = main([
        "parse", {str(sample_md)!r}, "--chunk", "--target", "50", "--overlap", "10", "--jsonl"
    ])
assert rc == 0
rows = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
assert len(rows) == 2 and rows[1]["locator"]["start_line"] == 3
print("IN_PROCESS_SMOKE_OK")
"""


def _venv_bin(venv_dir: Path, name: str) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / f"{name}.exe"
    return venv_dir / "bin" / name


def _verify_python_version(staging: Path, wheel: Path, sdist: Path, py_ver: str) -> None:
    print(f"\n=== Verifying Python {py_ver} ===", flush=True)
    expected_version = tomllib.loads((staging / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]["version"]

    with tempfile.TemporaryDirectory(prefix=f"docloc-py{py_ver}-") as tmp:
        tmp_path = Path(tmp)

        dev_venv = tmp_path / "dev-venv"
        _run(["uv", "venv", str(dev_venv), "--python", py_ver], cwd=staging)
        dev_py = _venv_bin(dev_venv, "python")
        _run(["uv", "pip", "install", "--python", str(dev_py), ".[dev]"], cwd=staging)
        _run([str(dev_py), "-m", "ruff", "check", "src", "tests", "scripts"], cwd=staging)
        _run([str(dev_py), "-m", "mypy", "--strict", "src/docloc"], cwd=staging)
        _run([str(dev_py), "-m", "pytest", "-q"], cwd=staging)

        install_venv = tmp_path / "install-venv"
        _run(["uv", "venv", str(install_venv), "--python", py_ver], cwd=staging)
        inst_py = _venv_bin(install_venv, "python")
        inst_cli = _venv_bin(install_venv, "docloc")
        _run(["uv", "pip", "install", "--python", str(inst_py), str(wheel)], cwd=staging)

        sample_dir = tmp_path / "中文 目录"
        sample_dir.mkdir(parents=True, exist_ok=True)
        sample_md = sample_dir / "测试 文档.md"
        sample_md.write_bytes("# 安装指南\r\n\r\n错误码 ERR-404 需核对配置。\r\n".encode())

        smoke_script = tmp_path / "smoke.py"
        smoke_script.write_text(
            _build_smoke_script(sample_md, expected_version),
            encoding="utf-8",
            newline="\n",
        )
        _run([str(inst_py), str(smoke_script)], cwd=staging)

        ver_out = subprocess.run(
            [str(inst_cli), "--version"], capture_output=True, text=True, check=True
        )
        if expected_version not in ver_out.stdout:
            raise SystemExit(f"CLI --version did not emit {expected_version}: {ver_out.stdout!r}")

        args = ["parse", str(sample_md), "--chunk", "--target", "50", "--overlap", "10", "--jsonl"]
        mod_out = subprocess.run(
            [str(inst_py), "-m", "docloc", *args], capture_output=True, check=True
        )
        exe_out = subprocess.run([str(inst_cli), *args], capture_output=True, check=True)
        if mod_out.stdout != exe_out.stdout:
            raise SystemExit("CLI parity mismatch between `python -m docloc` and `docloc`")
        if "错误码 ERR-404".encode() not in exe_out.stdout:
            raise SystemExit("CLI output did not emit expected UTF-8 Chinese text")

        sdist_venv = tmp_path / "sdist-venv"
        _run(["uv", "venv", str(sdist_venv), "--python", py_ver], cwd=staging)
        sdist_py = _venv_bin(sdist_venv, "python")
        sdist_cli = _venv_bin(sdist_venv, "docloc")
        _run(["uv", "pip", "install", "--python", str(sdist_py), str(sdist)], cwd=staging)
        _run(
            [
                str(sdist_py),
                "-c",
                (
                    "from pathlib import Path; import docloc; "
                    f"assert docloc.__version__ == {expected_version!r}; "
                    "assert (Path(docloc.__file__).parent / 'py.typed').is_file()"
                ),
            ],
            cwd=tmp_path,
        )
        sdist_ver_out = subprocess.run(
            [str(sdist_cli), "--version"], capture_output=True, text=True, check=True
        )
        if expected_version not in sdist_ver_out.stdout:
            raise SystemExit(
                f"sdist CLI --version did not emit {expected_version}: {sdist_ver_out.stdout!r}"
            )
        print(
            f"[ok] Python {py_ver} isolated wheel, sdist & CLI parity checks passed",
            flush=True,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify docloc release readiness.")
    parser.add_argument(
        "--python",
        dest="pythons",
        action="append",
        default=[],
        help="Python version to test (repeatable; defaults to 3.11 and 3.12).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Optional directory to copy verified sdist and wheel artifacts into.",
    )
    args = parser.parse_args(argv)
    pythons = args.pythons or ["3.11", "3.12"]

    repo_root = Path(__file__).resolve().parents[1]
    _check_readme(repo_root / "README.md")

    with tempfile.TemporaryDirectory(prefix="docloc-stage-") as stage_root:
        staging = Path(stage_root) / "docloc"
        shutil.copytree(repo_root, staging, ignore=shutil.ignore_patterns(*IGNORE_NAMES))
        dist_dir = Path(stage_root) / "dist"
        _run(["uv", "build", "--out-dir", str(dist_dir)], cwd=staging)

        wheels = sorted(dist_dir.glob("*.whl"))
        sdists = sorted(dist_dir.glob("*.tar.gz"))
        if len(wheels) != 1 or len(sdists) != 1:
            raise SystemExit(f"expected 1 wheel and 1 sdist, found {wheels} and {sdists}")
        wheel, sdist = wheels[0], sdists[0]
        _check_wheel_metadata(wheel)
        _check_sdist_contents(sdist)
        _run(["uvx", "twine>=6.1", "check", "--strict", str(wheel), str(sdist)], cwd=staging)

        for py_ver in pythons:
            _verify_python_version(staging, wheel, sdist, py_ver)

        if args.out_dir is not None:
            out_dir = args.out_dir if args.out_dir.is_absolute() else (repo_root / args.out_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            for old in out_dir.glob("docloc-*"):
                old.unlink()
            shutil.copy2(wheel, out_dir / wheel.name)
            shutil.copy2(sdist, out_dir / sdist.name)
            print(f"\n[SUCCESS] Verified release artifacts written to {out_dir}", flush=True)
        else:
            print("\n[SUCCESS] All release checks passed", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
