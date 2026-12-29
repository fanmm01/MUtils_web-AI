"""Zero-dependency command-line interface for inspecting and chunking documents."""

from __future__ import annotations

import argparse
import json
import sys

from docloc import __version__
from docloc.chunking import Chunker
from docloc.errors import ParseError
from docloc.models import ChunkOptions
from docloc.parsers.base import ParseOptions
from docloc.parsers.registry import ParserRegistry

_DEFAULT_MAX_BYTES = 200 * 1024 * 1024


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level ``docloc`` argument parser."""
    parser = argparse.ArgumentParser(
        prog="docloc",
        description="Parse and chunk documents while preserving original source locators.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    cap_parser = subparsers.add_parser(
        "capabilities",
        help="Show runtime availability for each registered file format.",
    )
    cap_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit capabilities as a JSON array.",
    )

    parse_parser = subparsers.add_parser(
        "parse",
        help="Parse a document (and optionally split it into located chunks).",
    )
    parse_parser.add_argument("path", help="Path to the file to parse.")
    parse_parser.add_argument("--kind", default=None, help="Override file extension (e.g. md).")
    parse_parser.add_argument(
        "--chunk",
        action="store_true",
        help="Split parsed blocks into structure-aware chunks.",
    )
    parse_parser.add_argument("--target", type=int, default=400, help="Target tokens per chunk.")
    parse_parser.add_argument("--overlap", type=int, default=60, help="Overlap tokens.")
    parse_parser.add_argument(
        "--min-word-ratio",
        type=float,
        default=0.2,
        help="Minimum alphanumeric character ratio for a chunk (0 disables filtering).",
    )
    parse_parser.add_argument(
        "--table-mode",
        choices=("row", "budget"),
        default="row",
        help="Table chunking mode: one row per chunk ('row') or token-budgeted ('budget').",
    )
    parse_parser.add_argument("--document-id", default=None, help="Optional opaque document ID.")
    parse_parser.add_argument(
        "--max-bytes",
        type=int,
        default=_DEFAULT_MAX_BYTES,
        help="Maximum accepted file size in bytes.",
    )
    parse_parser.add_argument("--pdf-password", default=None, help="Optional PDF password.")
    parse_parser.add_argument(
        "--allow-ocr-required",
        action="store_true",
        help="Return empty_pages/needs_ocr instead of failing on image-only PDFs.",
    )
    output_group = parse_parser.add_mutually_exclusive_group()
    output_group.add_argument("--json", action="store_true", dest="as_json", help="JSON output.")
    output_group.add_argument("--jsonl", action="store_true", help="JSON Lines output.")

    return parser


def _write_line(text: str, *, error: bool = False) -> None:
    """Write a UTF-8 line to stdout/stderr with fallback for bufferless text streams."""
    stream = sys.stderr if error else sys.stdout
    buffer = getattr(stream, "buffer", None)
    if buffer is not None:
        buffer.write((text + "\n").encode("utf-8"))
        buffer.flush()
        return
    stream.write(text + "\n")
    stream.flush()


def _preview_line(text: str, limit: int = 100) -> str:
    single = " ".join(text.split())
    if len(single) <= limit:
        return single
    return single[: limit - 3].rstrip() + "..."


def _run_capabilities(as_json: bool) -> int:
    caps = ParserRegistry().capabilities()
    if as_json:
        _write_line(json.dumps([cap.to_dict() for cap in caps], ensure_ascii=False))
        return 0
    for cap in caps:
        if cap.available:
            _write_line(f"{cap.kind}: available")
        else:
            detail = f" ({cap.diagnostic})" if cap.diagnostic else ""
            _write_line(f"{cap.kind}: unavailable{detail}")
    return 0


def _run_parse(args: argparse.Namespace) -> int:
    parse_options = ParseOptions(
        max_bytes=args.max_bytes,
        pdf_password=args.pdf_password,
        fail_on_ocr_required=not args.allow_ocr_required,
    )
    document = ParserRegistry().parse_file(args.path, kind=args.kind, options=parse_options)
    chunks = None
    if args.chunk:
        chunk_options = ChunkOptions(
            target_tokens=args.target,
            overlap_tokens=args.overlap,
            min_word_ratio=args.min_word_ratio,
            table_mode=args.table_mode,
        )
        chunks = Chunker().split(document, chunk_options, document_id=args.document_id)

    if args.jsonl:
        items = chunks if chunks is not None else document.blocks
        for item in items:
            _write_line(json.dumps(item.to_dict(), ensure_ascii=False))
        return 0

    if args.as_json:
        payload: dict[str, object] = (
            {"document": document.to_dict(), "chunks": [chunk.to_dict() for chunk in chunks]}
            if chunks is not None
            else document.to_dict()
        )
        _write_line(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    source_label = document.source_name or args.path
    header = f"{source_label} [{document.format}] blocks={len(document.blocks)}"
    if chunks is not None:
        header += f" chunks={len(chunks)}"
    _write_line(header)
    if document.diagnostics:
        _write_line("diagnostics: " + "; ".join(document.diagnostics))

    if chunks is not None:
        for chunk in chunks:
            _write_line(
                f"[{chunk.ordinal}] {chunk.locator.format_label()}: {_preview_line(chunk.text)}"
            )
    else:
        for idx, block in enumerate(document.blocks):
            _write_line(f"[{idx}] {block.locator.format_label()}: {_preview_line(block.text)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning POSIX exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "capabilities":
            return _run_capabilities(args.as_json)
        return _run_parse(args)
    except ParseError as exc:
        _write_line(f"{exc.code.value}: {exc.message}", error=True)
        return 2
    except (ValueError, OSError) as exc:
        _write_line(str(exc), error=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = ["build_parser", "main"]
