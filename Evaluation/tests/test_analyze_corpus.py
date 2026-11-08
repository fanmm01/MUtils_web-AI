"""Corpus analysis: hash pinning, root escape and format statistics."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from Evaluation.analyze_corpus import analyze_corpus, compare_chunking
from Evaluation.dataset import Manifest


def _doc(path: str, sha: str, *, fmt: str = "md", key: str = "doc") -> dict[str, str]:
    return {
        "document_key": key,
        "kb_id": "kb1",
        "path": path,
        "sha256": sha,
        "format": fmt,
        "version_id": "v1",
        "license": "test license",
        "group": "g1",
    }


def _manifest(documents: list[dict[str, str]], *, approved: bool = True) -> Manifest:
    return Manifest.model_validate(
        {"corpus_id": "c", "license_approved": approved, "documents": documents}
    )


def _write(root: Path, relative: str, text: str) -> str:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_analyze_rejects_unapproved_license(tmp_path: Path) -> None:
    """The model already refuses it; the analyzer must not rely on that alone."""
    sha = _write(tmp_path, "docs/a.md", "hello")
    manifest = _manifest([_doc("docs/a.md", sha)]).model_copy(update={"license_approved": False})
    with pytest.raises(ValueError, match="explicit license approval"):
        analyze_corpus(manifest, tmp_path)


def test_manifest_rejects_an_unapproved_license_at_parse_time(tmp_path: Path) -> None:
    sha = _write(tmp_path, "docs/a.md", "hello")
    with pytest.raises(ValueError, match="approved corpus license"):
        _manifest([_doc("docs/a.md", sha)], approved=False)


def test_analyze_rejects_hash_mismatch(tmp_path: Path) -> None:
    _write(tmp_path, "docs/a.md", "hello")
    with pytest.raises(ValueError, match="hash mismatch for doc"):
        analyze_corpus(_manifest([_doc("docs/a.md", "0" * 64)]), tmp_path)


def test_analyze_rejects_a_linked_file_even_without_os_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Platform-independent: simulate ``islink`` for the last path component."""
    root = tmp_path / "corpus"
    sha = _write(root, "docs/link.md", "secret")
    real_islink = os.path.islink
    target = root / "docs" / "link.md"

    def fake_islink(path: object) -> bool:
        return Path(path) == target or real_islink(path)

    monkeypatch.setattr(os.path, "islink", fake_islink)
    with pytest.raises(ValueError, match="through symlink"):
        analyze_corpus(_manifest([_doc("docs/link.md", sha)]), root)


def test_analyze_rejects_a_junction_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows junction: ``is_junction()`` true even though ``islink()`` is false."""
    root = tmp_path / "corpus"
    sha = _write(root, "docs/a.md", "hello")
    target = root / "docs"

    def fake_is_junction(self: Path) -> bool:
        return self == target

    monkeypatch.setattr(Path, "is_junction", fake_is_junction, raising=False)
    with pytest.raises(ValueError, match="through symlink"):
        analyze_corpus(_manifest([_doc("docs/a.md", sha)]), root)


def test_analyze_accepts_real_symlinks_when_the_platform_allows(tmp_path: Path) -> None:
    root = tmp_path / "corpus"
    root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    sha = hashlib.sha256(b"secret").hexdigest()
    link = root / "docs" / "link.md"
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires unavailable privileges")
    with pytest.raises(ValueError, match="outside authorized root|through symlink"):
        analyze_corpus(_manifest([_doc("docs/link.md", sha)]), root)


def test_analyze_rejects_a_directory_entry(tmp_path: Path) -> None:
    (tmp_path / "docs" / "a.md").mkdir(parents=True)
    with pytest.raises(ValueError, match="outside authorized root"):
        analyze_corpus(_manifest([_doc("docs/a.md", "0" * 64)]), tmp_path)


def test_analyze_counts_formats_and_text_lengths(tmp_path: Path) -> None:
    md = _write(tmp_path, "docs/a.md", "安装步骤")
    txt = _write(tmp_path, "docs/b.txt", "backup")
    xlsx = _write(tmp_path, "sheets/c.xlsx", "binary-ish")
    manifest = _manifest(
        [
            _doc("docs/a.md", md, key="a"),
            _doc("docs/b.txt", txt, fmt="txt", key="b"),
            _doc("sheets/c.xlsx", xlsx, fmt="xlsx", key="c"),
        ]
    )
    profile = analyze_corpus(manifest, tmp_path)
    assert profile["documents"] == 3
    assert profile["formats"] == {"md": 1, "txt": 1, "xlsx": 1}
    assert profile["text_character_lengths"] == [4, 6]
    assert profile["other_formats_not_parsed"] == 1


def test_analyze_rejects_non_utf8_text(tmp_path: Path) -> None:
    raw = b"\xff\xfe\x00\x00"
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "bad.md").write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    with pytest.raises(UnicodeDecodeError):
        analyze_corpus(_manifest([_doc("docs/bad.md", sha)]), tmp_path)


def test_analyze_ignores_text_decoding_for_binary_formats(tmp_path: Path) -> None:
    raw = b"\xff\xfe\x00\x00"
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "sheet.xlsx").write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    profile = analyze_corpus(_manifest([_doc("docs/sheet.xlsx", sha, fmt="xlsx")]), tmp_path)
    assert profile["text_character_lengths"] == []
    assert profile["other_formats_not_parsed"] == 1


def test_compare_chunking_reports_empty_chunks_and_boundaries() -> None:
    report = compare_chunking(
        {"a": ["hello world", "   "], "b": []},
        ["doc1", "doc2"],
    )
    assert report["a"] == {
        "chunks": 2,
        "empty": 1,
        "boundary_examples": ["hello world", "   "],
    }
    assert report["b"]["chunks"] == 0
    assert report["documents_observed"] == 2


def test_script_guard_adds_the_repo_root_to_sys_path() -> None:
    """A direct ``python Evaluation/analyze_corpus.py`` run has no package.

    Executed in-process (``__package__`` empty) so coverage sees the guard; a
    subprocess would be invisible unless COVERAGE_PROCESS_START is configured.
    """
    import runpy
    import sys

    from Evaluation.analyze_corpus import __file__ as module_file

    saved = sys.argv
    sys.argv = [module_file, "--help"]
    try:
        with pytest.raises(SystemExit) as exit_info:
            runpy.run_path(module_file, run_name="__main__")
    finally:
        sys.argv = saved
    assert exit_info.value.code == 0


def test_module_runs_as_a_script(tmp_path: Path, capsys) -> None:
    """Cover the ``python -m`` entry guard without a second interpreter."""
    import runpy
    import sys
    import warnings

    sha = _write(tmp_path, "docs/a.md", "hello")
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "corpus_id": "c",
                "license_approved": True,
                "documents": [_doc("docs/a.md", sha)],
            }
        ),
        encoding="utf-8",
    )
    argv = [
        "analyze_corpus",
        "--manifest",
        str(manifest_path),
        "--root",
        str(tmp_path),
    ]
    saved = sys.argv
    sys.argv = argv
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            runpy.run_module("Evaluation.analyze_corpus", run_name="__main__")
    finally:
        sys.argv = saved
    assert json.loads(capsys.readouterr().out)["documents"] == 1


def test_main_prints_a_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from Evaluation import analyze_corpus as module

    sha = _write(tmp_path, "docs/a.md", "hello")
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "corpus_id": "c",
                "license_approved": True,
                "documents": [_doc("docs/a.md", sha)],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "sys.argv",
        ["analyze_corpus", "--manifest", str(manifest_path), "--root", str(tmp_path)],
    )
    module.main()
    printed = json.loads(capsys.readouterr().out)
    assert printed["documents"] == 1
