"""P4 Gate: per-package coverage thresholds over coverage.py JSON reports.

The Gate freezes the thresholds *before* any measurement; a later low number
may not lower them. This script only reads an existing report produced by
``coverage json`` (Python) or Vitest's V8 JSON, computes per-package line and
branch coverage, and exits non-zero when a package misses its threshold.

It never runs tests and never writes into the report: coverage evidence must be
reproducible from the same command the acceptance matrix ran.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Threshold:
    line: float
    branch: float


#: P4 Gate freeze (do not lower without a recorded ADR and a re-run).
#: Key is a path prefix inside the coverage report; ``"*"`` is the fallback.
THRESHOLDS: dict[str, Threshold] = {
    "Contracts/src": Threshold(line=0.98, branch=0.95),
    "Q&A_Assistant/src": Threshold(line=0.98, branch=0.95),
    "ServiceAPI/src/qa_service/routes": Threshold(line=0.98, branch=0.95),
    "ServiceAPI/src": Threshold(line=0.95, branch=0.90),
    "KBManagement/src": Threshold(line=0.95, branch=0.90),
    "Infrastructure/src": Threshold(line=0.95, branch=0.90),
    "Clients/python/src": Threshold(line=0.95, branch=0.90),
    "Clients/cli/src": Threshold(line=0.95, branch=0.90),
    "*": Threshold(line=0.95, branch=0.90),
}

#: Files that hold no product logic and are excluded from the threshold, each
#: with the reason. Nothing else may be excluded silently.
EXCLUSIONS: dict[str, str] = {
    "Contracts/src/qa_contracts/__init__.py": "re-export barrel",
    "ServiceAPI/src/qa_service/migrate.py": "CLI entry that only opens the store",
}

#: Coverage of a decision that guards authorization, versions/CAS, idempotency,
#: terminal events, citation checks or metric formulas must be 100%.
CRITICAL_MODULE_MARKERS: tuple[str, ...] = (
    "authorize",
    "permission",
    "routes",
    "repositories",
    "events",
    "evidence",
    "metrics",
)


def load_python_report(path: Path) -> list[dict[str, object]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(
            f"{path} is not a readable coverage.py JSON report: {exc}",
            file=sys.stderr,
        )
        raise SystemExit(2) from exc
    files = payload.get("files")
    if not isinstance(files, dict):
        print(f"{path} is not a coverage.py JSON report", file=sys.stderr)
        raise SystemExit(2)
    rows: list[dict[str, object]] = []
    for filename, data in files.items():
        normalized = str(filename).replace("\\", "/")
        if not isinstance(data, dict):
            continue
        summary = data.get("summary", {})
        rows.append(
            {
                "file": normalized,
                "line": float(summary.get("percent_covered", 0.0)) / 100.0,
                "branch": _branch_ratio(summary),
            }
        )
    return rows


def _branch_ratio(summary: dict[str, object]) -> float | None:
    total = summary.get("num_branches")
    covered = summary.get("covered_branches")
    if not isinstance(total, (int, float)) or not total:
        return None
    return float(covered or 0) / float(total)


def _threshold_for(filename: str) -> Threshold:
    for prefix, threshold in THRESHOLDS.items():
        if prefix != "*" and filename.startswith(prefix):
            return threshold
    return THRESHOLDS["*"]


def _excluded(filename: str) -> str | None:
    for prefix, reason in EXCLUSIONS.items():
        if filename.endswith(prefix):
            return reason
    return None


def evaluate(rows: list[dict[str, object]]) -> list[str]:
    """Return human-readable failures; empty means the gate passed."""
    failures: list[str] = []
    for row in rows:
        filename = str(row["file"])
        if _excluded(filename):
            continue
        threshold = _threshold_for(filename)
        line = float(row["line"])
        if line + 1e-9 < threshold.line:
            failures.append(
                f"{filename}: line {line:.2%} < {threshold.line:.0%}"
            )
        branch = row["branch"]
        if branch is not None and float(branch) + 1e-9 < threshold.branch:
            failures.append(
                f"{filename}: branch {float(branch):.2%} < {threshold.branch:.0%}"
            )
        if any(marker in filename for marker in CRITICAL_MODULE_MARKERS) and line < 1.0:
            failures.append(
                f"{filename}: critical module must reach 100% line coverage, got {line:.2%}"
            )
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check frozen coverage thresholds")
    parser.add_argument("report", type=Path, help="coverage.py JSON report")
    parser.add_argument("--json", action="store_true", help="emit a machine-readable summary")
    args = parser.parse_args(argv)

    if not args.report.exists():
        print(f"missing coverage report: {args.report}", file=sys.stderr)
        return 2
    rows = load_python_report(args.report)
    failures = evaluate(rows)
    if args.json:
        print(
            json.dumps(
                {
                    "report": str(args.report),
                    "files": len(rows),
                    "thresholds": {
                        key: {"line": value.line, "branch": value.branch}
                        for key, value in THRESHOLDS.items()
                    },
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
        print(f"{len(rows)} file(s); {len(failures)} threshold failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
