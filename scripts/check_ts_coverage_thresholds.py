"""P4 Gate: TypeScript coverage thresholds over Vitest's V8 JSON report.

The Gate freezes the TS thresholds before any measurement and never edits the
report. It fails closed: a missing/unreadable report, a report with no
in-scope production file, or a coverage row outside the three front-end
packages is an error rather than a silent pass.

Run inside Vitest (see ``WebUI/package.json`` ``test:coverage``)::

    node scripts/run-bin.mjs vitest vitest run \
      --config ../tests/frontend/vitest.config.ts --coverage \
      --coverage.reporter=json --coverage.reportsDirectory=<dir>
    node ../../scripts/check_ts_coverage_thresholds.py <dir>/coverage-final.json

The V8 provider's JSON reporter writes ``coverage-final.json`` in Istanbul
shape; for each file we compute statement, branch and function ratios from the
``statementMap``/``s``, ``branchMap``/``b`` and ``fnMap``/``f`` maps.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True, slots=True)
class Threshold:
    line: float
    branch: float
    function: float


#: Frozen before measurement. Do not lower without a recorded ADR and re-run.
THRESHOLDS: dict[str, Threshold] = {
    "WebUI/src": Threshold(line=0.95, branch=0.90, function=0.95),
    "WebWidget/src": Threshold(line=0.95, branch=0.90, function=0.95),
    "Clients/typescript/src": Threshold(line=0.95, branch=0.90, function=0.95),
}

#: Product files that must reach 100% line coverage (security/state machines).
CRITICAL_PREFIXES: tuple[str, ...] = (
    "Clients/typescript/src/sse.ts",
    "WebWidget/src/state.ts",
    "WebUI/src/state.ts",
)

#: Declared exclusions with a reason; generated/asset files only, never product
#: logic. ``types.ts`` is a pure ``export type`` barrel: it emits no statements,
#: so a statement threshold cannot apply to it.
EXCLUSIONS: dict[str, str] = {
    "Clients/typescript/src/generated/": "generator-produced contract types",
    "Clients/typescript/src/index.ts": "re-export barrel",
    "Clients/typescript/src/types.ts": "type-only public barrel; no runtime statements",
    "WebWidget/dist/": "build output (declaration files), not source",
}

#: Non-executable assets that may appear in a coverage report; a statement
#: threshold is meaningless for them and they are not product logic either.
NON_CODE_SUFFIXES: tuple[str, ...] = (".css", ".scss", ".svg", ".html", ".d.ts")

TEST_ROOTS: tuple[str, ...] = ("tests/",)


def _repo_relative(filename: str) -> str | None:
    path = Path(filename.replace("\\", "/"))
    resolved = (path if path.is_absolute() else ROOT / path).resolve(strict=False)
    try:
        return resolved.relative_to(ROOT).as_posix()
    except ValueError:
        return None


def _ratio(covered: int, total: int) -> float | None:
    return None if not total else covered / total


def _statement_counts(data: dict[str, object]) -> tuple[int, int]:
    statements = data.get("statementMap")
    hits = data.get("s")
    if not isinstance(statements, dict) or not isinstance(hits, dict):
        raise ValueError("coverage file lacks statementMap/s")
    total = len(statements)
    covered = sum(1 for key in statements if int(hits.get(key, 0)) > 0)
    return covered, total


def _branch_counts(data: dict[str, object]) -> tuple[int, int]:
    branches = data.get("branchMap")
    hits = data.get("b")
    if not isinstance(branches, dict) or not isinstance(hits, dict):
        return 0, 0
    total = 0
    covered = 0
    for key, entry in branches.items():
        locations = entry.get("locations") if isinstance(entry, dict) else None
        counts = hits.get(key)
        if not isinstance(locations, list) or not isinstance(counts, list):
            continue
        total += len(locations)
        covered += sum(1 for value in counts if int(value) > 0)
    return covered, total


def _function_counts(data: dict[str, object]) -> tuple[int, int]:
    functions = data.get("fnMap")
    hits = data.get("f")
    if not isinstance(functions, dict) or not isinstance(hits, dict):
        return 0, 0
    total = len(functions)
    covered = sum(1 for key in functions if int(hits.get(key, 0)) > 0)
    return covered, total


def load_report(path: Path) -> list[dict[str, object]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"{path} is not a readable Vitest JSON coverage report: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if not isinstance(payload, dict) or not payload:
        print(f"{path} contains no file coverage", file=sys.stderr)
        raise SystemExit(2)
    rows: list[dict[str, object]] = []
    for filename, data in payload.items():
        if not isinstance(data, dict):
            continue
        normalized = str(filename).replace("\\", "/")
        statement_covered, statement_total = _statement_counts(data)
        branch_covered, branch_total = _branch_counts(data)
        function_covered, function_total = _function_counts(data)
        rows.append(
            {
                "file": normalized,
                "line": _ratio(statement_covered, statement_total),
                "branch": _ratio(branch_covered, branch_total),
                "function": _ratio(function_covered, function_total),
            }
        )
    return rows


def scope_of(filename: str) -> str:
    relative = _repo_relative(filename)
    if relative is None:
        return "out_of_scope"
    if relative.endswith(NON_CODE_SUFFIXES):
        return "asset"
    if any(relative.startswith(root) for root in TEST_ROOTS):
        return "test"
    if any(relative.startswith(root) for root in THRESHOLDS):
        return "product"
    return "out_of_scope"


def _threshold_for(relative: str) -> Threshold:
    for prefix, threshold in THRESHOLDS.items():
        if relative.startswith(prefix):
            return threshold
    raise ValueError(f"no threshold for {relative}")


def _excluded(relative: str) -> str | None:
    for prefix, reason in EXCLUSIONS.items():
        if relative.startswith(prefix):
            return reason
    return None


def evaluate(rows: list[dict[str, object]]) -> list[str]:
    failures: list[str] = []
    for row in rows:
        filename = str(row["file"])
        relative = _repo_relative(filename)
        if relative is None:
            failures.append(f"{filename}: coverage file is outside this repository")
            continue
        if scope_of(filename) != "product":
            continue
        reason = _excluded(relative)
        if reason is not None:
            continue
        threshold = _threshold_for(relative)
        line = row["line"]
        if line is None:
            failures.append(f"{relative}: no statement coverage")
        elif float(line) + 1e-9 < threshold.line:
            failures.append(f"{relative}: line {float(line):.2%} < {threshold.line:.0%}")
        branch = row["branch"]
        if branch is not None and float(branch) + 1e-9 < threshold.branch:
            failures.append(f"{relative}: branch {float(branch):.2%} < {threshold.branch:.0%}")
        function = row["function"]
        if function is not None and float(function) + 1e-9 < threshold.function:
            failures.append(
                f"{relative}: function {float(function):.2%} < {threshold.function:.0%}"
            )
        if relative in CRITICAL_PREFIXES:
            if line is None:
                failures.append(f"{relative}: critical module has no statement coverage")
            elif float(line) < 1.0:
                failures.append(
                    f"{relative}: critical module must reach 100% line coverage, "
                    f"got {float(line):.2%}"
                )
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check frozen TypeScript coverage thresholds")
    parser.add_argument("report", type=Path, help="Vitest JSON coverage report")
    parser.add_argument("--json", action="store_true", help="emit a machine-readable summary")
    args = parser.parse_args(argv)

    if not args.report.exists():
        print(f"missing coverage report: {args.report}", file=sys.stderr)
        return 2
    rows = load_report(args.report)
    scopes = {"product": 0, "test": 0, "asset": 0, "out_of_scope": 0}
    for row in rows:
        scopes[scope_of(str(row["file"]))] += 1
    if scopes["product"] == 0:
        print(
            f"coverage report has no in-scope product file: {args.report}",
            file=sys.stderr,
        )
        return 2
    failures = evaluate(rows)
    if args.json:
        print(
            json.dumps(
                {
                    "report": str(args.report),
                    "files": len(rows),
                    "scopes": scopes,
                    "thresholds": {
                        key: {
                            "line": value.line,
                            "branch": value.branch,
                            "function": value.function,
                        }
                        for key, value in THRESHOLDS.items()
                    },
                    "critical": list(CRITICAL_PREFIXES),
                    "exclusions": EXCLUSIONS,
                    "failures": failures,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        for failure in failures:
            print(failure)
        print(
            f"{len(rows)} file(s) "
            f"({scopes['product']} product, {scopes['test']} test, "
            f"{scopes['asset']} asset, {scopes['out_of_scope']} out of scope); "
            f"{len(failures)} threshold failure(s)"
        )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
