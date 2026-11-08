"""Read licensed source files only after digest verification; no synthetic corpus scores."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from Evaluation.dataset import Manifest, load_manifest


def _no_symlink_components(root: Path, relative_path: str) -> bool:
    current = root
    for part in Path(relative_path).parts:
        current = current / part
        if os.path.islink(current):
            return False
        is_junction = getattr(current, "is_junction", lambda: False)()
        if is_junction:
            return False
    return True


def analyze_corpus(manifest: Manifest, root: Path) -> dict[str, object]:
    if not manifest.license_approved:
        raise ValueError("corpus requires explicit license approval")
    root = root.resolve(strict=True)
    formats: Counter[str] = Counter()
    lengths: list[int] = []
    for doc in manifest.documents:
        file = (root / doc.path).resolve(strict=True)
        if (
            not file.is_relative_to(root)
            or not file.is_file()
            or not _no_symlink_components(root, doc.path)
        ):
            raise ValueError("corpus file outside authorized root or reached through symlink")
        raw = file.read_bytes()
        if hashlib.sha256(raw).hexdigest() != doc.sha256:
            raise ValueError(f"hash mismatch for {doc.document_key}")
        if doc.format.lower() in {"md", "txt"}:
            lengths.append(len(raw.decode("utf-8")))
        formats[doc.format.lower()] += 1
    return {
        "documents": len(manifest.documents),
        "formats": dict(formats),
        "text_character_lengths": sorted(lengths),
        "other_formats_not_parsed": sum(
            count for fmt, count in formats.items() if fmt not in {"md", "txt"}
        ),
    }


def compare_chunking(profiles: dict[str, list[str]], documents: list[str]) -> dict[str, object]:
    """Character-boundary diagnostic; never substitutes for indexed chunk evidence."""
    return {
        name: {
            "chunks": len(chunks),
            "empty": sum(not chunk.strip() for chunk in chunks),
            "boundary_examples": [chunk[-40:] for chunk in chunks[:3]],
        }
        for name, chunks in profiles.items()
    } | {"documents_observed": len(documents)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect licensed, hash-verified corpus files")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(analyze_corpus(load_manifest(args.manifest), args.root), ensure_ascii=False))


if __name__ == "__main__":
    main()
