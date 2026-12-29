"""Tests for optional dependency isolation, serialization round-trips, and CLI."""

from __future__ import annotations

import builtins
import importlib.util
import io
import json
from pathlib import Path

import pytest

from docloc import (
    Chunk,
    ErrorCode,
    Locator,
    LocatorKind,
    ParsedBlock,
    ParsedDocument,
    ParseError,
    ParseOptions,
    ParserRegistry,
    TableRow,
    parse_and_chunk,
    parse_bytes,
    parse_stream,
)
from docloc.cli import main


def test_capabilities_reflect_missing_optional_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, package: str | None = None):
        if name in {"docx", "openpyxl", "pypdf"}:
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    caps = {cap.kind: cap for cap in ParserRegistry().capabilities()}

    assert caps["md"].available is True
    assert caps["markdown"].available is True
    assert caps["txt"].available is True

    for kind, pkg in (("docx", "python-docx"), ("xlsx", "openpyxl"), ("pdf", "pypdf")):
        assert caps[kind].available is False
        assert caps[kind].extra is None
        assert pkg in caps[kind].diagnostic
        assert "required dependencies" in caps[kind].diagnostic


def test_parse_raises_parser_unavailable_when_optional_dep_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_import = builtins.__import__

    def fake_import(name: str, globals=None, locals=None, fromlist=(), level=0):
        root = name.split(".", 1)[0]
        if root in {"docx", "openpyxl", "pypdf"}:
            raise ImportError(f"simulated missing dependency: {root}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    for kind, pkg in (("docx", "python-docx"), ("xlsx", "openpyxl"), ("pdf", "pypdf")):
        with pytest.raises(ParseError) as exc_info:
            parse_bytes(b"placeholder", kind=kind)
        assert exc_info.value.code == ErrorCode.PARSER_UNAVAILABLE
        assert pkg in exc_info.value.message
        assert "required dependencies" in exc_info.value.message

    # Core text/markdown parsing continues to work with zero optional deps.
    doc = parse_bytes("# 标题\n\n正文内容。\n".encode(), kind="md")
    assert len(doc.blocks) == 2
    assert doc.blocks[0].heading == "标题"


def test_parse_stream_reads_through_short_reads_and_checks_the_limit() -> None:
    class ShortStream(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            return super().read(min(size, 3))

    data = b"first\nlast"
    options = ParseOptions(max_bytes=len(data))
    doc = parse_stream(ShortStream(data), kind="txt", options=options)
    assert doc.reading_text == "first\nlast"

    stream = ShortStream(data + b"extra")
    with pytest.raises(ParseError) as exc_info:
        parse_stream(stream, kind="txt", options=options)
    assert exc_info.value.code == ErrorCode.FILE_TOO_LARGE
    assert stream.tell() == len(data) + 1


def test_models_json_serialization_round_trip(tmp_path: Path) -> None:
    md_file = tmp_path / "sample.md"
    md_file.write_text("# 概述\n\n包含标识 ERR-404 的说明。\n", encoding="utf-8")
    doc, chunks = parse_and_chunk(md_file, target_tokens=100, overlap_tokens=10, document_id="doc1")

    doc_round = ParsedDocument.from_dict(json.loads(json.dumps(doc.to_dict())))
    assert doc_round == doc

    chunk_round = [Chunk.from_dict(json.loads(json.dumps(c.to_dict()))) for c in chunks]
    assert chunk_round == chunks

    table_row = TableRow(row_number=3, cells=("host", "127.0.0.1"))
    assert TableRow.from_dict(json.loads(json.dumps(table_row.to_dict()))) == table_row

    table_block = ParsedBlock(
        text="host\t127.0.0.1",
        locator=Locator(kind=LocatorKind.EXCEL_RANGE, sheet="Cfg", cell_range="A3:B3"),
        heading="Cfg",
        rows=(table_row,),
    )
    assert ParsedBlock.from_dict(json.loads(json.dumps(table_block.to_dict()))) == table_block


def test_cli_capabilities_and_parse_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["capabilities"]) == 0
    cap_text = capsys.readouterr().out
    assert "md: available" in cap_text

    assert main(["capabilities", "--json"]) == 0
    cap_json = json.loads(capsys.readouterr().out)
    assert any(item["kind"] == "md" and item["available"] is True for item in cap_json)

    md_file = tmp_path / "guide.md"
    md_file.write_text("# 安装\n\n步骤一：配置 ERR-404。\n", encoding="utf-8")

    assert main(["parse", str(md_file)]) == 0
    plain = capsys.readouterr().out
    assert "guide.md [md]" in plain
    assert "L1:" in plain

    rc = main(["parse", str(md_file), "--chunk", "--target", "50", "--overlap", "10", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["document"]["format"] == "md"
    assert len(payload["chunks"]) == 2

    assert main(["parse", str(md_file), "--chunk", "--jsonl"]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert len(lines) == 2
    assert lines[0]["locator"]["kind"] == "markdown_lines"


def test_cli_error_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "absent.md"
    assert main(["parse", str(missing)]) == 2
    assert capsys.readouterr().err.strip()

    directory = tmp_path / "a_dir"
    directory.mkdir()
    assert main(["parse", str(directory)]) == 2
    assert capsys.readouterr().err.strip()

    unknown = tmp_path / "binary.exe"
    unknown.write_bytes(b"MZ")
    assert main(["parse", str(unknown)]) == 2
    assert "UNSUPPORTED_FORMAT" in capsys.readouterr().err


def test_cli_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    import docloc

    with pytest.raises(SystemExit) as exc_info:
        main(["--version"])
    assert exc_info.value.code == 0
    assert docloc.__version__ in capsys.readouterr().out


def test_parse_file_does_not_ignore_explicit_empty_kind(tmp_path: Path) -> None:
    md_file = tmp_path / "guide.md"
    md_file.write_text("# Title\n", encoding="utf-8")
    with pytest.raises(ParseError) as exc_info:
        ParserRegistry().parse_file(md_file, kind="")
    assert exc_info.value.code == ErrorCode.UNSUPPORTED_FORMAT


def test_verify_release_deps_and_sdist_guardrails(tmp_path: Path) -> None:
    import importlib.util
    import tarfile
    import tomllib

    pkg_root = Path(__file__).resolve().parents[1]
    script_path = pkg_root / "scripts" / "verify_release.py"
    spec = importlib.util.spec_from_file_location("docloc_verify_release", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    pyproject = tomllib.loads((pkg_root / "pyproject.toml").read_text(encoding="utf-8"))
    declared = {
        dep.split(">=", 1)[0].split("<", 1)[0].strip().lower().replace("_", "-")
        for dep in pyproject["project"]["dependencies"]
    }
    assert mod.EXPECTED_REQUIRED_DEPS == declared
    assert "striprtf" not in mod.EXPECTED_REQUIRED_DEPS
    readme_text = (pkg_root / "README.md").read_text(encoding="utf-8")
    assert "striprtf" not in readme_text
    mod._check_readme(pkg_root / "README.md")

    def _make_tar(target: Path, names: list[str]) -> None:
        with tarfile.open(target, "w:gz") as tf:
            for name in names:
                raw = b"ok"
                info = tarfile.TarInfo(name=name)
                info.size = len(raw)
                tf.addfile(info, io.BytesIO(raw))

    clean = tmp_path / "docloc-0.3.0.tar.gz"
    _make_tar(
        clean,
        [
            "docloc-0.3.0/pyproject.toml",
            "docloc-0.3.0/LICENSE",
            "docloc-0.3.0/README.md",
            "docloc-0.3.0/src/docloc/__init__.py",
            "docloc-0.3.0/src/docloc/py.typed",
        ],
    )
    mod._check_sdist_contents(clean)

    for forbidden in (
        "docloc-0.3.0/uv.lock",
        "docloc-0.3.0/.gitattributes",
        "docloc-0.3.0/.workflow/docloc-ci.yml",
    ):
        dirty = tmp_path / "dirty.tar.gz"
        _make_tar(
            dirty,
            [
                "docloc-0.3.0/pyproject.toml",
                "docloc-0.3.0/LICENSE",
                "docloc-0.3.0/README.md",
                "docloc-0.3.0/src/docloc/__init__.py",
                "docloc-0.3.0/src/docloc/py.typed",
                forbidden,
            ],
        )
        with pytest.raises(SystemExit, match="forbidden"):
            mod._check_sdist_contents(dirty)


def test_cli_redirect_stdout_unicode_spaces_and_crlf(tmp_path: Path) -> None:
    import contextlib
    import io

    nested = tmp_path / "中文 目录"
    nested.mkdir()
    md_file = nested / "配置 指南.md"
    md_file.write_bytes("# 标题\r\n\r\n包含错误码 ERR-404。\r\n".encode())

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = main(
            ["parse", str(md_file), "--chunk", "--target", "50", "--overlap", "10", "--jsonl"]
        )
    assert rc == 0
    rows = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
    assert len(rows) == 2
    assert rows[1]["locator"]["start_line"] == 3
    assert "ERR-404" in rows[1]["text"]
