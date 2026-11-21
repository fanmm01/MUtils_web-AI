"""Exercise CLI selection and published search through the real API and worker."""

from __future__ import annotations

import argparse
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from docx import Document
from openpyxl import Workbook
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))

from tests.course_format_fixtures import MARKERS, write_corpus, write_scan  # noqa: E402

LOCATORS = {
    "fixture.md": {"kind": "markdown_lines", "start_line": 1},
    "fixture.txt": {"kind": "text_lines", "start_line": 1, "end_line": 2},
    "fixture.docx": {"kind": "word_paragraph", "paragraph": 0},
    "fixture.xlsx": {"kind": "excel_range", "sheet": "Fixture", "cell_range": "A1:B1"},
    "fixture.pdf": {"kind": "pdf_page", "page": 2},
    "legacy.doc": {"kind": "word_paragraph", "paragraph": 0},
    "legacy.xls": {"kind": "excel_range", "sheet": "Fixture", "cell_range": "A1:B1"},
    "scan.pdf": {"kind": "pdf_page", "page": 2},
}
EXTENDED = {
    "legacy.doc": "historicalword",
    "legacy.xls": "historicalsheet",
    "scan.pdf": "SCANNED ORCHID",
}


def write_extended(work: Path, corpus: Path) -> None:
    office = shutil.which("soffice.com") or shutil.which("soffice") or shutil.which("libreoffice")
    if not office or not shutil.which("tesseract"):
        raise RuntimeError("--extended requires LibreOffice and Tesseract on PATH")
    word = Document()
    word.add_paragraph(EXTENDED["legacy.doc"])
    word.save(work / "legacy.docx")
    workbook = Workbook()
    workbook.active.title = "Fixture"
    workbook.active.append(["key", EXTENDED["legacy.xls"]])
    workbook.save(work / "legacy.xlsx")
    profile = (work / "fixture-profile").as_uri()
    for source, target in (("legacy.docx", "doc:MS Word 97"), ("legacy.xlsx", "xls:MS Excel 97")):
        subprocess.run(
            [office, f"-env:UserInstallation={profile}", "--headless",
             "--convert-to", target, "--outdir", str(corpus), str(work / source)],
            capture_output=True, timeout=60, check=True,
        )
    scan = corpus / "scan.pdf"
    write_scan(scan, EXTENDED["scan.pdf"])
    assert not any(page.extract_text().strip() for page in PdfReader(scan).pages)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extended", action="store_true", help="also verify DOC, XLS and OCR")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    probe = runpy.run_path(str(Path(__file__).with_name("live_probe.py")))
    request, cli = probe["request"], probe["cli"]

    with tempfile.TemporaryDirectory(prefix="qa-item1-") as directory:
        work = Path(directory)
        corpus = work / "corpus"
        write_corpus(corpus)
        markers = MARKERS.copy()
        if args.extended:
            write_extended(work, corpus)
            markers.update(EXTENDED)
        env = {key: value for key, value in os.environ.items() if not key.startswith("QA_")}
        env.update(
            PYTHONUTF8="1", QA_MODE="operational", QA_HOST="127.0.0.1",
            QA_DATA_DIR=str(work / "data"), QA_CHUNK_TARGET_TOKENS="120",
            QA_CHUNK_OVERLAP_TOKENS="20", QA_SOURCE_ROOTS=json.dumps({"formats": str(corpus)}),
            QA_OCR_LANGUAGE="eng" if args.extended else "",
        )
        subprocess.run([sys.executable, "-m", "qa_service.migrate"], env=env, check=True)
        with probe["api"](env, "keyword", work) as client:
            kb = cli(client, "kb", "create", "--name", "Dimension 1 format check")["kb_id"]
            source = request(client, "POST", f"/v1/kbs/{kb}/sources", json={
                "kind": "local_root", "root_id": "formats", "display_name": "Fixture directory",
                "source_id": "course_formats", "kb_id": kb, "revision": "initial",
            })["source_id"]

            def import_paths(paths: list[str]) -> dict:
                common = ["--kb", kb, "--source", source]
                for path in paths:
                    common.extend(["--path", path])
                preview = cli(client, "content", "import-preview", *common)
                job = cli(
                    client, "content", "import", *common, "--preview-hash", preview["preview_hash"]
                )
                subprocess.run(
                    [sys.executable, "-m", "qa_service.worker", "--once"],
                    env=env, timeout=150, check=True,
                )
                result = request(client, "GET", f"/v1/jobs/{job['job_id']}")
                assert result["state"] == "succeeded", result
                version = result["result_version_id"]
                assert request(client, "GET", f"/v1/kbs/{kb}")["active_version_id"] == version
                return {
                    "added": preview["added"], "job": result,
                    "snapshot": request(client, "GET", f"/v1/versions/{version}"),
                }

            chosen = ["fixture.md", "fixture.txt"]
            partial = import_paths(chosen)
            assert sorted(partial["added"]) == chosen, partial
            first = partial["snapshot"]["document_revisions"]
            assert len(first) == len(chosen), partial
            full = import_paths([])
            assert sorted(full["added"]) == sorted(set(markers) - set(chosen)), full
            all_revisions = full["snapshot"]["document_revisions"]
            assert len(all_revisions) == len(markers), all_revisions
            assert {key: all_revisions[key] for key in first} == first
            version = full["snapshot"]["version_id"]
            selection = {"mode": "explicit", "targets": [{"kb_id": kb, "version_id": version}]}
            hits = {}
            for path, text in markers.items():
                response = request(client, "POST", "/v1/search", json={
                    "question": text, "selection": selection, "top_k": 1,
                })
                hit = response["hits"][0]
                assert text.casefold() in hit["text"].casefold(), (path, hit)
                for key, expected in LOCATORS[path].items():
                    assert hit["locator"][key] == expected, (path, hit)
                hits[path] = {"text": hit["text"], "locator": hit["locator"]}
            probe["write"](args.output, {
                "partial": partial, "full": full, "indexed_formats": hits,
            })
            print(f"Verified {len(hits)} files after partial and then full CLI import.")


if __name__ == "__main__":
    main()
