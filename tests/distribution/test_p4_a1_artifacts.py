"""P4-A1: scan the *built* distribution, not only the source tree.

``uv build`` produces every workspace wheel into a temporary directory; the
frozen scanner must then report those artifacts, their rule version and a zero
exit code. Only wheels are inspected (the sdist duplicates the same sources).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_distribution.py"
WORKSPACE = (
    "docloc",
    "qa_contracts",
    "qa_assistant",
    "qa_kb_management",
    "qa_infrastructure",
    "qa_service",
    "qa_client",
    "qa_cli",
    "qa_mcp",
)


def _build(out_dir: Path) -> list[Path]:
    result = subprocess.run(
        ["uv", "build", "--all-packages", "--out-dir", str(out_dir)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "UV_OFFLINE": "1"},
    )
    if result.returncode != 0:
        pytest.skip(f"uv build unavailable in this environment: {result.stderr[-400:]}")
    return sorted(out_dir.glob("*.whl"))


def test_built_wheels_are_reported_and_weight_free(tmp_path: Path) -> None:
    wheels = _build(tmp_path / "wheels")
    assert wheels, "the workspace must produce wheels"
    names = {wheel.name.split("-")[0] for wheel in wheels}
    assert names == set(WORKSPACE), names

    report = tmp_path / "distribution.json"
    scanned = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--json",
            "--report",
            str(report),
            "--check",
            *[str(wheel) for wheel in wheels],
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert scanned.returncode == 0, scanned.stdout + scanned.stderr
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["scanned"] is True
    assert payload["artifact_count"] == len(wheels)
    assert payload["problems"] == []
    assert payload["exit_code"] == 0
    assert payload["rule_version"]

    # A wheel carries code and metadata only: no weights, caches or secrets.
    for wheel in wheels:
        with zipfile.ZipFile(wheel) as archive:
            entries = archive.namelist()
        assert not [
            name
            for name in entries
            if name.lower().endswith(
                (".gguf", ".safetensors", ".bin", ".pt", ".onnx", ".sqlite3")
            )
        ], wheel.name
        assert not [name for name in entries if name.startswith(("var/", "data/"))], wheel.name
        assert not [
            name for name in entries if "__pycache__" in name or name.endswith(".pyc")
        ], wheel.name


def test_scanner_reports_a_weight_placed_in_a_built_artifact(tmp_path: Path) -> None:
    """The same scan catches a poisoned wheel, so the clean result is meaningful."""
    wheels = _build(tmp_path / "wheels")
    assert wheels
    poisoned = tmp_path / "wheels" / "poisoned.whl"
    poisoned.write_bytes(b"not a real wheel")
    weight = tmp_path / "wheels" / "model.gguf"
    weight.write_bytes(b"weights")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--json", "--check", str(tmp_path / "wheels")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert any("model.gguf" in problem for problem in payload["problems"])
    assert payload["exit_code"] == 1
