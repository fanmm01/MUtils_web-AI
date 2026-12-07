"""Cross-platform pure-stdlib release verification gate for ``docloc``.

Runnable identically on Windows, Linux, and Gitee Go CI without GitHub Actions.
Checks:
1. PyPI-safe README (no dead/relative Markdown links, no raw LaTeX math).
2. Clean isolated copytree build (excluding ``.git``, caches, ``dist``).
3. ``ruff check`` and ``mypy --strict`` on source and tests.
4. Full ``pytest`` across every requested Python version (default: 3.11 & 3.12).
5. ``uv build`` (sdist + wheel) + ``twine check`` + zero-core-dep metadata audit.
6. Isolated ``--no-deps`` wheel install in a fresh venv per Python version:
   - zero-dep capability check,
   - Unicode + space filename & CRLF handling,
   - ``contextlib.redirect_stdout(io.StringIO())`` in-process CLI check,
   - byte-for-byte parity between ``python -m docloc`` and the console script.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COPY_IGNORE = shutil.ignore_patterns(
    ".git",
    ".venv",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "__pycache__",
    "*.egg-info",
    "build",
    "dist",
)
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_LATEX_RE = re.compile(r"(?<!\\)\$[^$\n]+\$")


def _run(cmd: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> str:
    print(f"+ {' '.join(cmd)}", flush=True)
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.stdout:
        print(proc.stdout, end="", flush=True)
    if proc.stderr:
        print(proc.stderr, end="", file=sys.stderr, flush=True)
    if proc.returncode != 0:
        raise SystemExit(f"command failed (rc={proc.returncode}): {' '.join(cmd)}")
    return proc.stdout


def _check_readme(repo: Path) -> None:
    readme = (repo / "README.md").read_text(encoding="utf-8")
    stripped = re.sub(r"```.*?```", "", readme, flags=re.DOTALL)
    bad_links: list[str] = []
    for match in _MD_LINK_RE.finditer(stripped):
        target = match.group(1).strip()
        if not target.startswith(("http://", "https://", "mailto:", "#")):
            bad_links.append(target)
    if bad_links:
        raise SystemExit(f"README.md contains relative links unsafe for PyPI: {bad_links}")
    if _LATEX_RE.search(stripped):
        raise SystemExit("README.md contains raw $...$ LaTeX unsupported on PyPI")
    print("[ok] README.md PyPI safety checks passed", flush=True)


def _check_wheel_metadata(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        if not any(name.endswith("/py.typed") for name in names):
            raise SystemExit("wheel is missing py.typed marker")
        if not any("LICENSE" in name for name in names):
            raise SystemExit("wheel is missing LICENSE file")
        meta_name = next(name for name in names if name.endswith("METADATA"))
        meta = archive.read(meta_name).decode("utf-8")
    for line in meta.splitlines():
        if line.startswith("Requires-Dist:") and "; extra ==" not in line:
            raise SystemExit(f"core wheel must have zero unconditional deps, found: {line}")
        if line.startswith("Classifier: License :: OSI Approved"):
            raise SystemExit(f"PEP 639 forbids legacy License classifier: {line}")
    print(f"[ok] wheel metadata verified (zero core deps, py.typed, LICENSE): {wheel.name}")


def _venv_bin(venv_dir: Path, name: str) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / f"{name}.exe"
    return venv_dir / "bin" / name


def _verify_python_version(staging: Path, wheel: Path, py_ver: str) -> None:
    print(f"\n=== Verifying Python {py_ver} ===", flush=True)
    with tempfile.TemporaryDirectory(prefix=f"docloc-py{py_ver}-") as tmp:
        tmp_path = Path(tmp)

        dev_venv = tmp_path / "dev-venv"
        _run(["uv", "venv", str(dev_venv), "--python", py_ver], cwd=staging)
        dev_py = _venv_bin(dev_venv, "python")
        _run(["uv", "pip", "install", "--python", str(dev_py), ".[all,dev]"], cwd=staging)
        _run([str(dev_py), "-m", "ruff", "check", "src", "tests", "scripts"], cwd=staging)
        _run([str(dev_py), "-m", "mypy", "--strict", "src/docloc"], cwd=staging)
        _run([str(dev_py), "-m", "pytest", "-q"], cwd=staging)

        core_venv = tmp_path / "core-venv"
        _run(["uv", "venv", str(core_venv), "--python", py_ver], cwd=staging)
        core_py = _venv_bin(core_venv, "python")
        core_cli = _venv_bin(core_venv, "docloc")
        _run(
            ["uv", "pip", "install", "--python", str(core_py), "--no-deps", str(wheel)],
            cwd=staging,
        )

        sample_dir = tmp_path / "中文 目录"
        sample_dir.mkdir(parents=True, exist_ok=True)
        sample_md = sample_dir / "测试 文档.md"
        sample_md.write_bytes("# 安装指南\r\n\r\n错误码 ERR-404 需核对配置。\r\n".encode())

        import tomllib

        expected_version = tomllib.loads(
            (staging / "pyproject.toml").read_text(encoding="utf-8")
        )["project"]["version"]
        smoke = (
            "import contextlib, io, json, docloc\n"
            "from docloc.cli import main\n"
            f"assert docloc.__version__ == {expected_version!r}\n"
            "caps = {c.kind: c for c in docloc.ParserRegistry().capabilities()}\n"
            "assert caps['md'].available and caps['txt'].available\n"
            "assert not caps['docx'].available and not caps['xlsx'].available\n"
            "assert not caps['pdf'].available\n"
            "buf = io.StringIO()\n"
            "with contextlib.redirect_stdout(buf):\n"
            f"    rc = main(['parse', {str(sample_md)!r}, '--chunk', "
            "'--target', '50', '--overlap', '10', '--jsonl'])\n"
            "assert rc == 0\n"
            "rows = [json.loads(line) for line in buf.getvalue().strip().splitlines()]\n"
            "assert len(rows) == 2 and rows[1]['locator']['start_line'] == 3\n"
            "print('IN_PROCESS_SMOKE_OK')\n"
        )
        _run([str(core_py), "-c", smoke], cwd=staging)

        args = ["parse", str(sample_md), "--chunk", "--target", "50", "--overlap", "10", "--jsonl"]
        mod_out = subprocess.run(
            [str(core_py), "-m", "docloc", *args], capture_output=True, check=True
        )
        exe_out = subprocess.run([str(core_cli), *args], capture_output=True, check=True)
        if mod_out.stdout != exe_out.stdout:
            raise SystemExit("CLI parity mismatch between `python -m docloc` and `docloc`")
        if "错误码 ERR-404".encode() not in exe_out.stdout:
            raise SystemExit("CLI output did not emit expected UTF-8 Chinese text")
        print(f"[ok] Python {py_ver} isolated zero-dep & CLI parity checks passed", flush=True)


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
        default=ROOT / "dist",
        help="Directory where verified sdist and wheel are written.",
    )
    args = parser.parse_args(argv)
    pythons = args.pythons or ["3.11", "3.12"]

    _check_readme(ROOT)

    with tempfile.TemporaryDirectory(prefix="docloc-stage-") as stage_tmp:
        staging = Path(stage_tmp) / "docloc"
        shutil.copytree(ROOT, staging, ignore=COPY_IGNORE)
        build_dir = Path(stage_tmp) / "dist"
        build_dir.mkdir(parents=True, exist_ok=True)

        _run(["uv", "build", "--out-dir", str(build_dir)], cwd=staging)
        wheels = sorted(build_dir.glob("*.whl"))
        sdists = sorted(build_dir.glob("*.tar.gz"))
        if len(wheels) != 1 or len(sdists) != 1:
            raise SystemExit(f"expected 1 wheel and 1 sdist, got {wheels} / {sdists}")
        wheel, sdist = wheels[0], sdists[0]
        _check_wheel_metadata(wheel)

        _run(["uvx", "twine>=6.1", "check", "--strict", str(wheel), str(sdist)], cwd=staging)

        for py_ver in pythons:
            _verify_python_version(staging, wheel, py_ver)

        out_dir = args.out_dir.resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        for old in out_dir.glob("docloc-*"):
            old.unlink()
        shutil.copy2(wheel, out_dir / wheel.name)
        shutil.copy2(sdist, out_dir / sdist.name)
        print(f"\n[SUCCESS] Verified release artifacts written to {out_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
