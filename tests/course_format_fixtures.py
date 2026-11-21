"""Generate the mixed-format corpus shared by the browser and CLI checks."""

from __future__ import annotations

import io
import sys
from pathlib import Path

from docx import Document
from openpyxl import Workbook
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

MARKERS = {
    "fixture.md": "orchidmarkdown",
    "fixture.txt": "cobalttxt",
    "fixture.docx": "mapleword",
    "fixture.xlsx": "silversheet",
    "fixture.pdf": "vermilionpdf",
}


def add_text_page(writer: PdfWriter, text: str) -> None:
    page = writer.add_blank_page(width=500, height=180)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    content = DecodedStreamObject()
    content.set_data(f"BT /F1 28 Tf 20 80 Td ({text}) Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)


def write_corpus(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "fixture.md").write_text(
        f"**{MARKERS['fixture.md']}**\n", encoding="utf-8"
    )
    (directory / "fixture.txt").write_text(
        f"# {MARKERS['fixture.txt']}\n第二行\n", encoding="utf-16"
    )
    document = Document()
    document.add_paragraph(MARKERS["fixture.docx"])
    document.save(directory / "fixture.docx")
    workbook = Workbook()
    workbook.active.title = "Fixture"
    workbook.active.append(["key", MARKERS["fixture.xlsx"]])
    workbook.save(directory / "fixture.xlsx")
    pdf = PdfWriter()
    pdf.add_blank_page(width=500, height=180)
    add_text_page(pdf, MARKERS["fixture.pdf"])
    pdf.write(directory / "fixture.pdf")


def write_scan(path: Path, text: str) -> None:
    from pypdfium2 import PdfDocument

    source = PdfWriter()
    add_text_page(source, text)
    buffer = io.BytesIO()
    source.write(buffer)
    with PdfDocument(buffer.getvalue()) as rendered:
        bitmap = rendered[0].render(scale=2, grayscale=True)
        try:
            image = DecodedStreamObject()
            image.update({
                NameObject("/Type"): NameObject("/XObject"),
                NameObject("/Subtype"): NameObject("/Image"),
                NameObject("/Width"): NumberObject(bitmap.width),
                NameObject("/Height"): NumberObject(bitmap.height),
                NameObject("/ColorSpace"): NameObject("/DeviceGray"),
                NameObject("/BitsPerComponent"): NumberObject(8),
            })
            image.set_data(b"".join(
                bytes(bitmap.buffer[start:start + bitmap.width])
                for start in range(0, bitmap.stride * bitmap.height, bitmap.stride)
            ))
        finally:
            bitmap.close()

    scan = PdfWriter()
    scan.add_blank_page(width=500, height=180)
    page = scan.add_blank_page(width=500, height=180)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/XObject"): DictionaryObject({NameObject("/Im1"): scan._add_object(image)}),
    })
    content = DecodedStreamObject()
    content.set_data(b"q 500 0 0 180 0 0 cm /Im1 Do Q")
    page[NameObject("/Contents")] = scan._add_object(content)
    scan.write(path)


if __name__ == "__main__":
    write_corpus(Path(sys.argv[1]))
