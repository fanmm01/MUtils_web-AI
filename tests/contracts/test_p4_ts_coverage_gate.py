"""P4 Gate: the TypeScript coverage-threshold script must fail closed."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_ts_coverage_thresholds.py"

RUN = [sys.executable, str(SCRIPT)]


def _load():
    spec = importlib.util.spec_from_file_location("ts_coverage_gate", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _coverage(
    number: int = 1,
    covered: int | None = None,
    branches: int = 0,
    hit_branches: int = 0,
    functions: int = 0,
    hit_functions: int = 0,
) -> dict[str, object]:
    covered = number if covered is None else covered
    statement_map = {str(i): {"start": {"line": i + 1}} for i in range(number)}
    statement_hits = {str(i): 1 for i in range(covered)}
    branch_map = {str(i): {"locations": [{}, {}]} for i in range(branches)}
    branch_hits = {
        str(i): ([1, 1] if i < hit_branches else [0, 0]) for i in range(branches)
    }
    function_map = {str(i): {} for i in range(functions)}
    function_hits = {str(i): (1 if i < hit_functions else 0) for i in range(functions)}
    return {
        "statementMap": statement_map,
        "s": statement_hits,
        "branchMap": branch_map,
        "b": branch_hits,
        "fnMap": function_map,
        "f": function_hits,
    }


def _report(tmp_path: Path, files: dict[str, dict[str, object]]) -> Path:
    path = tmp_path / "coverage-final.json"
    path.write_text(json.dumps(files), encoding="utf-8")
    return path


def _row(filename: Path | str, line: float = 0.0) -> dict[str, object]:
    return {"file": str(filename), "line": line, "branch": line, "function": line}


def _run(path: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*RUN, str(path), *extra], capture_output=True, text=True, check=False
    )


def test_full_coverage_passes(tmp_path: Path) -> None:
    module = _load()
    data = _coverage(10, branches=4, hit_branches=4, functions=2, hit_functions=2)
    path = _report(tmp_path, {"WebUI/src/state.ts": data})
    assert module.evaluate(module.load_report(path)) == []


def test_low_statement_coverage_fails(tmp_path: Path) -> None:
    module = _load()
    path = _report(tmp_path, {"WebWidget/src/view.ts": _coverage(10, covered=5)})
    failures = module.evaluate(module.load_report(path))
    assert any("line 50.00% < 95%" in item for item in failures)


def test_low_branch_coverage_fails(tmp_path: Path) -> None:
    module = _load()
    path = _report(
        tmp_path,
        {"Clients/typescript/src/client.ts": _coverage(10, branches=10, hit_branches=1)},
    )
    failures = module.evaluate(module.load_report(path))
    assert any("branch 10.00% < 90%" in item for item in failures)


def test_low_function_coverage_fails(tmp_path: Path) -> None:
    module = _load()
    path = _report(
        tmp_path,
        {"WebUI/src/pages/models.ts": _coverage(10, functions=4, hit_functions=1)},
    )
    failures = module.evaluate(module.load_report(path))
    assert any("function 25.00% < 95%" in item for item in failures)


def test_critical_module_requires_one_hundred_percent(tmp_path: Path) -> None:
    module = _load()
    path = _report(tmp_path, {"Clients/typescript/src/sse.ts": _coverage(10, covered=9)})
    failures = module.evaluate(module.load_report(path))
    assert any("critical module must reach 100%" in item for item in failures)


def test_generated_types_are_excluded_with_a_reason() -> None:
    module = _load()
    assert module.EXCLUSIONS["Clients/typescript/src/generated/"].strip()
    generated = ROOT / "Clients/typescript/src/generated/openapi.ts"
    assert module.evaluate([_row(generated)]) == []


def test_type_only_barrel_and_assets_are_not_statement_thresholds() -> None:
    module = _load()
    for name in ("Clients/typescript/src/types.ts", "WebUI/src/styles.css"):
        assert module.scope_of(str(ROOT / name)) in {"asset", "product"}
        assert module.evaluate([_row(ROOT / name)]) == []
    assert module.scope_of(str(ROOT / "WebUI/src/styles.css")) == "asset"
    assert module.scope_of(str(ROOT / "Clients/typescript/src/types.ts")) == "product"
    assert "Clients/typescript/src/types.ts" in module.EXCLUSIONS
    assert module.EXCLUSIONS["Clients/typescript/src/types.ts"].strip()


def test_declaration_output_under_dist_is_not_source() -> None:
    module = _load()
    dist = ROOT / "WebWidget/dist/types/WebWidget/src/state.d.ts"
    assert module.scope_of(str(dist)) == "asset"
    assert module.evaluate([_row(dist)]) == []


def test_tests_are_not_product_code() -> None:
    module = _load()
    for name in ("tests/frontend/admin.spec.ts", "tests/frontend/e2e/admin.e2e.ts"):
        assert module.scope_of(str(ROOT / name)) == "test"
    assert module.evaluate([_row(ROOT / "tests/frontend/admin.spec.ts")]) == []


def test_absolute_paths_are_anchored_to_this_repo(tmp_path: Path) -> None:
    module = _load()
    real = ROOT / "WebUI" / "src" / "state.ts"
    assert module.scope_of(str(real)) == "product"
    assert module.scope_of(str(real).replace("\\", "/")) == "product"
    outside = tmp_path / "WebUI" / "src" / "state.ts"
    assert module.scope_of(str(outside)) == "out_of_scope"
    assert any("outside this repository" in item for item in module.evaluate([_row(outside, 1.0)]))


def test_missing_or_corrupt_report_fails_closed(tmp_path: Path) -> None:
    absent = tmp_path / "absent.json"
    result = _run(absent)
    assert result.returncode == 2 and "missing coverage report" in result.stderr
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("not-json", encoding="utf-8")
    result = _run(corrupt)
    assert result.returncode == 2 and "not a readable" in result.stderr


def test_report_without_product_files_fails_closed(tmp_path: Path) -> None:
    path = _report(tmp_path, {"tests/frontend/admin.spec.ts": _coverage(4)})
    result = _run(path)
    assert result.returncode == 2
    assert "no in-scope product file" in result.stderr


def test_cli_reports_threshold_failure_with_exit_one(tmp_path: Path) -> None:
    path = _report(tmp_path, {"WebUI/src/state.ts": _coverage(10, covered=1)})
    result = _run(path)
    assert result.returncode == 1
    assert "threshold failure" in result.stdout


@pytest.mark.parametrize("package", ["WebUI/src", "WebWidget/src", "Clients/typescript/src"])
def test_frozen_packages_and_thresholds(package: str) -> None:
    module = _load()
    threshold = module.THRESHOLDS[package]
    assert threshold.line >= 0.95
    assert threshold.branch >= 0.90
    assert threshold.function >= 0.95
