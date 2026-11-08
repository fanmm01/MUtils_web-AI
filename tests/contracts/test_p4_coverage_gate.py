"""P4 Gate: the coverage-threshold script itself must fail closed.

The P4 plan forbids lowering thresholds after seeing a low number and forbids
silent exclusions. These tests feed synthetic coverage.py JSON into the script's
evaluator so the gate can be checked without installing coverage.py.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_coverage_thresholds.py"


def _load_module():
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("coverage_gate", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # ``dataclass`` resolves ``cls.__module__`` through ``sys.modules``.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _report(tmp_path: Path, files: dict[str, dict[str, object]]) -> Path:
    payload = {"files": {name: {"summary": summary} for name, summary in files.items()}}
    path = tmp_path / "coverage.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _summary(percent: float, branches: int = 0, covered: int = 0) -> dict[str, object]:
    return {
        "percent_covered": percent,
        "num_branches": branches,
        "covered_branches": covered,
    }


def test_fully_covered_contract_passes(tmp_path: Path) -> None:
    module = _load_module()
    path = _report(
        tmp_path,
        {"Contracts/src/qa_contracts/answers.py": _summary(100.0, 10, 10)},
    )
    rows = module.load_python_report(path)
    assert module.evaluate(rows) == []


def test_low_line_coverage_fails(tmp_path: Path) -> None:
    module = _load_module()
    path = _report(
        tmp_path,
        {"Contracts/src/qa_contracts/answers.py": _summary(80.0, 10, 10)},
    )
    failures = module.evaluate(module.load_python_report(path))
    assert any("line 80.00% < 98%" in failure for failure in failures)


def test_low_branch_coverage_fails(tmp_path: Path) -> None:
    module = _load_module()
    path = _report(
        tmp_path,
        {"Infrastructure/src/qa_infrastructure/repositories.py": _summary(96.0, 10, 1)},
    )
    failures = module.evaluate(module.load_python_report(path))
    assert any("branch 10.00% < 90%" in failure for failure in failures)


def test_critical_module_requires_one_hundred_percent(tmp_path: Path) -> None:
    module = _load_module()
    path = _report(
        tmp_path,
        {"ServiceAPI/src/qa_service/routes/answers.py": _summary(99.0, 10, 10)},
    )
    failures = module.evaluate(module.load_python_report(path))
    assert any("critical module must reach 100%" in failure for failure in failures)


def test_exclusions_are_declared_with_reasons() -> None:
    module = _load_module()
    assert module.EXCLUSIONS
    assert all(reason.strip() for reason in module.EXCLUSIONS.values())
    rows = [
        {"file": "Contracts/src/qa_contracts/__init__.py", "line": 0.0, "branch": 0.0}
    ]
    assert module.evaluate(rows) == []


def test_thresholds_cover_each_owner_package() -> None:
    module = _load_module()
    prefixes = set(module.THRESHOLDS)
    for required in (
        "Contracts/src",
        "Q&A_Assistant/src",
        "ServiceAPI/src",
        "KBManagement/src",
        "Infrastructure/src",
        "Clients/python/src",
        "Clients/cli/src",
    ):
        assert required in prefixes, required


def test_missing_report_is_a_distinct_exit_code(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(tmp_path / "absent.json")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "missing coverage report" in result.stderr


def test_corrupt_report_fails_closed_instead_of_passing(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("not-json", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(corrupt)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "not a readable coverage.py JSON report" in result.stderr


def test_cli_reports_failure_with_nonzero_exit(tmp_path: Path) -> None:
    _load_module()
    path = _report(
        tmp_path,
        {"Contracts/src/qa_contracts/answers.py": _summary(50.0, 10, 10)},
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "threshold failure" in result.stdout


@pytest.mark.parametrize("prefix", ["Contracts/src", "Q&A_Assistant/src"])
def test_core_packages_have_the_strictest_threshold(prefix: str) -> None:
    module = _load_module()
    assert module.THRESHOLDS[prefix].line >= 0.98
    assert module.THRESHOLDS[prefix].branch >= 0.95
