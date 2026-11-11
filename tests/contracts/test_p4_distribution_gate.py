"""P4 Gate: distribution scanning must report what it did and did not check."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_distribution.py"


def _load():
    spec = importlib.util.spec_from_file_location("distribution_gate", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_scan_report_is_explicit_about_scope_and_exit_code() -> None:
    module = _load()
    report = module.DistributionReport(checked=["a", "b"])
    payload = module.scan_report(report, scanned=True, exit_code=0)
    assert payload["rule_version"] == module.DISTRIBUTION_RULE_VERSION
    assert payload["scanned"] is True
    assert payload["artifact_count"] == 2
    assert payload["problems"] == []
    assert payload["exit_code"] == 0
    assert isinstance(payload["ignored_directories"], list)


def test_scan_report_never_claims_an_unscanned_default_is_clean() -> None:
    module = _load()
    report = module.DistributionReport()
    payload = module.scan_report(report, scanned=False, exit_code=0)
    assert payload["scanned"] is False
    assert payload["artifact_count"] == 0
    # The JSON round-trips and the exit code is part of the artifact.
    assert json.loads(json.dumps(payload))["exit_code"] == 0


def test_missing_scan_target_fails_closed(tmp_path: Path) -> None:
    """F11: a path that does not exist proves nothing and must not pass."""
    missing = tmp_path / "does-not-exist"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--json", "--check", str(missing)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["scanned"] is False
    assert payload["artifact_count"] == 0
    assert payload["missing"] == [str(missing)]
    assert payload["unscanned"] == [str(missing)]
    assert payload["exit_code"] == 1


def test_missing_target_does_not_poison_a_real_scan_but_still_fails(tmp_path: Path) -> None:
    module = _load()
    existing = tmp_path / "artifact.txt"
    existing.write_text("x", encoding="utf-8")
    report = module.scan_artifacts([existing, tmp_path / "absent.gguf"])
    assert report.checked
    assert report.missing == [str(tmp_path / "absent.gguf")]
    payload = module.scan_report(report, scanned=True, exit_code=1)
    assert payload["scanned"] is True
    assert payload["missing"] == [str(tmp_path / "absent.gguf")]


def test_missing_absolute_target_inside_repo_preserves_requested_path() -> None:
    """Absolute requests remain absolute even when the path is under ROOT."""
    module = _load()
    with tempfile.TemporaryDirectory(prefix="dist-gate-", dir=ROOT) as temp:
        missing = Path(temp) / "absent.gguf"
        assert missing.is_absolute() and not missing.exists()
        report = module.scan_artifacts([missing])
        assert report.checked == []
        assert report.missing == [str(missing)]
        payload = module.scan_report(report, scanned=bool(report.checked), exit_code=1)
        assert payload["unscanned"] == [str(missing)]
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--json", "--check", str(missing)],
            capture_output=True, text=True, check=False,
        )
        assert result.returncode == 1
        assert json.loads(result.stdout)["missing"] == [str(missing)]


def test_missing_relative_target_inside_repo_preserves_requested_path() -> None:
    module = _load()
    with tempfile.TemporaryDirectory(prefix="dist-gate-", dir=ROOT) as temp:
        missing = Path(temp).relative_to(ROOT) / "absent.gguf"
        assert not missing.is_absolute() and not missing.exists()
        report = module.scan_artifacts([missing])
        assert report.missing == [str(missing)]
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--json", "--check", str(missing)],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        assert result.returncode == 1
        assert json.loads(result.stdout)["unscanned"] == [str(missing)]


def test_missing_absolute_target_outside_repo_preserves_requested_path(tmp_path: Path) -> None:
    module = _load()
    assert not tmp_path.is_relative_to(ROOT)
    missing = tmp_path / "absent.gguf"
    report = module.scan_artifacts([missing])
    assert report.checked == [] and report.missing == [str(missing)]


def test_weight_suffixes_and_large_model_dirs_are_reported(tmp_path: Path) -> None:
    module = _load()
    weights = tmp_path / "artifact.gguf"
    weights.write_bytes(b"x")
    report = module.scan_artifacts([tmp_path])
    assert report.problems
    assert "weight file" in report.problems[0]


def test_ignored_directories_are_listed_not_silent() -> None:
    module = _load()
    payload = module.scan_report(
        module.DistributionReport(), scanned=True, exit_code=0
    )
    for required in (".git", ".venv", "node_modules", "__pycache__"):
        assert required in payload["ignored_directories"]


def test_default_targets_include_source_trees() -> None:
    module = _load()
    targets = {path.name for path in module.default_targets()}
    for required in ("Contracts", "Q&A_Assistant", "ServiceAPI", "tests", "docs"):
        assert required in targets, required
