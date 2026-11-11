"""Read local answer diagnostics without starting the API or changing its data.

Run with --include-payload only when the redacted local prompt/output is needed.
JSON goes to stdout, so callers can explicitly redirect it to an export file.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from qa_infrastructure.tracing import REASON_MESSAGES

MAX_PAYLOAD_BYTES = 2 * 1024 * 1024


def _no_links(path: Path) -> None:
    for part in (*reversed(path.parents), path):
        if part.is_symlink() or part.is_junction():
            raise ValueError("trace paths cannot follow links or junctions")


def _load_payload(data_dir: Path, relative: str) -> object:
    path = data_dir / relative
    root = data_dir / "logs" / "traces"
    _no_links(path)
    if not path.resolve().is_relative_to(root.resolve()) or path.suffix != ".json":
        raise ValueError("payload path is outside the local trace directory")
    with path.open("rb") as stream:
        content = stream.read(MAX_PAYLOAD_BYTES + 1)
    if len(content) > MAX_PAYLOAD_BYTES:
        raise ValueError("payload exceeds the local export size limit")
    return json.loads(content.decode("utf-8"))


def read_trace(
    data_dir: Path, answer_id: str, *, limit: int = 200, include_payload: bool = False
) -> list[dict]:
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    data_dir = data_dir.absolute()
    database = data_dir / "qa.sqlite3"
    _no_links(database)
    # mode=ro is essential: a mistyped data directory must never create a DB.
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT record_id, trace_id, answer_id, launch_id, call_id, stage, attempt,"
            " outcome, reason_code, payload_path, payload_digest, payload_bytes, truncated,"
            " created_at FROM answer_traces WHERE answer_id = ? ORDER BY created_at, record_id"
            " LIMIT ?", (answer_id, limit),
        ).fetchall()
    result = []
    for row in rows:
        record = dict(row)
        record["message"] = REASON_MESSAGES.get(record["reason_code"], "已记录本轮阶段摘要。")
        if include_payload and row["payload_path"]:
            try:
                record["payload"] = _load_payload(data_dir, row["payload_path"])
            except (OSError, ValueError, UnicodeError, RecursionError) as error:
                record["payload_error"] = type(error).__name__
        result.append(record)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read/export local answer trace JSON (read-only)")
    parser.add_argument("answer_id")
    parser.add_argument("--data-dir", type=Path, default=Path("var"))
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--include-payload", action="store_true",
                        help="include locally saved redacted prompts/output; never enables tracing")
    args = parser.parse_args(argv)
    try:
        rows = read_trace(args.data_dir, args.answer_id, limit=args.limit,
                          include_payload=args.include_payload)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"local trace unavailable: {type(error).__name__}\n")
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
