"""Wave 1 blind-review regression tests for KBManagement.

Covers B-P1-25, B-P1-34, B-P2-16, B-P2-21, and B-P2-23.
"""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
from pathlib import Path

import pytest

from kb_management.chunking import Chunker
from kb_management.content import ContentService
from kb_management.imports import FileResolver, ImportService, _upload_digest_key
from kb_management.parsers import ParseFailure, ParserRegistry, _render_ocr_page
from kb_management.personal_formats import code_document, markdown_document, split_frontmatter
from kb_management.reading import build_projection, build_projection_from_text, locate_chunk
from kb_management.sources import LocalSource, SourceRoot, _is_link_or_junction, _safe_child
from qa_contracts.errors import PermissionDenied, ValidationFailed
from qa_contracts.knowledge import (
    Chunk,
    ChunkProfile,
    ContentKind,
    KnowledgeBase,
    Locator,
    ManifestFile,
    PutDocument,
    Revision,
    Selection,
    SourceManifest,
)
from qa_infrastructure.repositories import (
    SQLiteContentRepository,
    SQLiteKnowledgeRepository,
    SQLiteQARepository,
)
from qa_infrastructure.sqlite import SQLiteStore


def _make_dir_link(link: Path, target: Path) -> None:
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("creating junctions or directory symlinks is unavailable")


# -- B-P1-34 (ContentService.put source-owned relative_path protection) ---


@pytest.mark.asyncio
async def test_b_p1_34_content_put_blocks_changing_source_owned_relative_path(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "kb.sqlite3")
    await store.migrate("head")
    await store.open()
    try:
        kb_repo = SQLiteKnowledgeRepository(store)
        content_repo = SQLiteContentRepository(store)
        qa_repo = SQLiteQARepository(store)
        kb = await kb_repo.create(KnowledgeBase(kb_id="kb1", name="docs", etag="e1"))
        service = ContentService(
            content=content_repo, qa_pairs=qa_repo, store=store, knowledge=kb_repo
        )

        # Seed a source-owned document revision directly.
        source_rev = Revision(
            revision_id="rev_src_1",
            document_id="doc_src_1",
            content_kind=ContentKind.DOCUMENT,
            source_id="src_local",
            relative_path="docs/original.md",
            normalized_text="original source text",
        )
        await content_repo.append_revision(
            "doc_src_1", source_rev, None, kb_id=kb.kb_id, title="original.md"
        )

        # Attempting to change relative_path on a source-owned document must fail.
        with pytest.raises(ValidationFailed) as excinfo:
            await service.put(
                PutDocument(
                    kb_id=kb.kb_id,
                    title="original.md",
                    text="tampered path",
                    relative_path="docs/renamed.md",
                    expected_revision_id="rev_src_1",
                ),
                document_id="doc_src_1",
            )
        assert any(
            detail.field == "relative_path"
            and "source-owned document relative_path cannot be changed" in detail.reason
            for detail in excinfo.value.details
        )
        # Revision was not modified.
        unchanged = await content_repo.get("doc_src_1")
        assert unchanged.revision.revision_id == "rev_src_1"
        assert unchanged.revision.relative_path == "docs/original.md"

        # Omitting relative_path succeeds and preserves original path & source_id.
        await service.put(
            PutDocument(
                kb_id=kb.kb_id,
                title="original.md",
                text="manual edit 1",
                expected_revision_id="rev_src_1",
            ),
            document_id="doc_src_1",
        )
        edited1 = await content_repo.get("doc_src_1")
        assert edited1.revision.source_id == "src_local"
        assert edited1.revision.relative_path == "docs/original.md"

        # Passing the exact same relative_path succeeds and preserves ownership.
        await service.put(
            PutDocument(
                kb_id=kb.kb_id,
                title="original.md",
                text="manual edit 2",
                relative_path="docs/original.md",
                expected_revision_id=edited1.revision.revision_id,
            ),
            document_id="doc_src_1",
        )
        edited2 = await content_repo.get("doc_src_1")
        assert edited2.revision.source_id == "src_local"
        assert edited2.revision.relative_path == "docs/original.md"

        # Manual (non-source-owned) documents may still change relative_path freely.
        created = await service.put(
            PutDocument(
                kb_id=kb.kb_id,
                title="manual",
                text="v1",
                relative_path="notes/a.md",
            )
        )
        assert created.document_id is not None
        manual1 = await content_repo.get(created.document_id)
        await service.put(
            PutDocument(
                kb_id=kb.kb_id,
                title="manual",
                text="v2",
                relative_path="notes/b.md",
                expected_revision_id=manual1.revision.revision_id,
            ),
            document_id=created.document_id,
        )
        manual2 = await content_repo.get(created.document_id)
        assert manual2.revision.relative_path == "notes/b.md"
    finally:
        await store.close()


# -- B-P1-25 (NTFS junctions / symlinks in scan, _safe_child, FileResolver, _resolve_under) --


@pytest.mark.asyncio
async def test_b_p1_25_local_scan_and_resolvers_block_junction_and_internal_bypass(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("external secret", encoding="utf-8")

    # Internal directory excluded via exclude_globs + junction pointing to it.
    private = root / "private"
    private.mkdir()
    (private / "hidden.md").write_text("internal secret", encoding="utf-8")
    (root / "public.md").write_text("public ok", encoding="utf-8")

    _make_dir_link(root / "ext_link", outside)
    _make_dir_link(root / "alias_private", private)

    assert _is_link_or_junction(root / "ext_link")
    assert _is_link_or_junction(root / "alias_private")

    # LocalSource.scan must not descend into junctions and must mark scan failed/incomplete.
    manifest = await LocalSource(SourceRoot("r1", root)).scan(
        Selection(exclude_globs=["private/*"])
    )
    assert manifest.scan_status == "failed"
    assert manifest.complete is False
    scanned_paths = {entry.relative_path for entry in manifest.files}
    assert scanned_paths == {"public.md"}

    # _safe_child refuses both external AND internal junctions before resolve().
    assert _safe_child(root, "public.md") == (root / "public.md").resolve()
    with pytest.raises(PermissionDenied):
        _safe_child(root, "ext_link/secret.md")
    with pytest.raises(PermissionDenied):
        _safe_child(root, "alias_private/hidden.md")

    # FileResolver.resolve refuses both external AND internal junctions before resolve().
    ext_bytes = (outside / "secret.md").read_bytes()
    hidden_bytes = (private / "hidden.md").read_bytes()
    resolver = FileResolver({"s1": root})
    for rel, raw_bytes in (
        ("ext_link/secret.md", ext_bytes),
        ("alias_private/hidden.md", hidden_bytes),
    ):
        bad_manifest = SourceManifest(
            source_id="s1",
            files=[
                ManifestFile(
                    relative_path=rel,
                    digest=hashlib.sha256(raw_bytes).hexdigest(),
                    size=len(raw_bytes),
                )
            ],
            scan_scope="partial",
            scan_status="succeeded",
            complete=False,
        )
        with pytest.raises(ValidationFailed):
            resolver.resolve("s1", bad_manifest)

    # ImportService._resolve_under refuses junctions inside upload storage too.
    upload_root = tmp_path / "uploads"
    upload_root.mkdir()
    digest = hashlib.sha256(ext_bytes).hexdigest()
    digest_dir = upload_root / _upload_digest_key(digest)
    digest_dir.mkdir()
    _make_dir_link(digest_dir / "linked", outside)
    upload_manifest = SourceManifest(
        source_id="u1",
        files=[
            ManifestFile(
                relative_path="linked/secret.md",
                digest=digest,
                size=len(ext_bytes),
            )
        ],
        scan_scope="partial",
        scan_status="succeeded",
        complete=False,
    )
    with pytest.raises(ValidationFailed):
        ImportService._resolve_under(upload_root, upload_manifest)


def test_b_p1_25_is_link_or_junction_monkeypatch_cross_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify component walking even on platforms without mklink / symlink privileges."""
    root = tmp_path / "root"
    sub = root / "nested" / "dir"
    sub.mkdir(parents=True)
    target = sub / "doc.md"
    target.write_text("hello", encoding="utf-8")

    monkeypatch.setattr(
        type(root),
        "is_junction",
        lambda self: self.name == "nested",
        raising=False,
    )
    assert _is_link_or_junction(root / "nested") is True
    with pytest.raises(PermissionDenied):
        _safe_child(root, "nested/dir/doc.md")

    raw = target.read_bytes()
    manifest = SourceManifest(
        source_id="s1",
        files=[
            ManifestFile(
                relative_path="nested/dir/doc.md",
                digest=hashlib.sha256(raw).hexdigest(),
                size=len(raw),
            )
        ],
        scan_scope="partial",
        scan_status="succeeded",
        complete=False,
    )
    with pytest.raises(ValidationFailed):
        FileResolver({"s1": root}).resolve("s1", manifest)


# -- B-P2-16 (code_document fenced reading_text line hint alignment) ------


@pytest.mark.asyncio
async def test_b_p2_16_code_document_repeated_lines_map_without_off_by_one() -> None:
    # 30 identical lines guarantee multiple matches so locate_chunk relies on line hints.
    source_code = "\n".join(["value = compute(item)"] * 30)
    parsed = await ParserRegistry().parse("py", io.BytesIO(source_code.encode("utf-8")))
    assert parsed.reading_format == "markdown"
    assert parsed.reading_text.startswith("```python\n")

    chunks = Chunker().split(
        parsed,
        kb_id="kb1",
        version_id="v1",
        revision_id="rev1",
        profile=ChunkProfile(target_tokens=50, overlap_tokens=10),
    )
    assert len(chunks) >= 2

    revision = Revision(
        revision_id="rev1",
        document_id="doc1",
        relative_path="app.py",
        normalized_text=source_code,
    )
    projection = build_projection_from_text(
        revision,
        chunks,
        text=parsed.reading_text,
        reading_format=parsed.reading_format,
    )
    for chunk in chunks:
        loc = projection.located(chunk.chunk_id)
        assert loc.status == "mapped", f"ordinal {chunk.ordinal} was {loc.status}"
        assert chunk.locator.start_line is not None and chunk.locator.end_line is not None
        expected_range = (chunk.locator.start_line + 1, chunk.locator.end_line + 1)
        assert loc.ranges == (expected_range,)
        start, end = loc.ranges[0]
        assert chunk.text in "\n".join(projection.lines[start - 1 : end])

    # Also verify exact full-line repeated chunks mapping to (2, 18) and (18, 31).
    full_line_chunks = [
        Chunk(
            chunk_id="ord0",
            kb_id="kb1",
            version_id="v1",
            revision_id="rev1",
            content_hash="h0",
            text="\n".join(["value = compute(item)"] * 17),
            locator=Locator(kind="text_lines", start_line=1, end_line=17),
            ordinal=0,
        ),
        Chunk(
            chunk_id="ord1",
            kb_id="kb1",
            version_id="v1",
            revision_id="rev1",
            content_hash="h1",
            text="\n".join(["value = compute(item)"] * 14),
            locator=Locator(kind="text_lines", start_line=17, end_line=30),
            ordinal=1,
        ),
    ]
    full_proj = build_projection_from_text(
        revision,
        full_line_chunks,
        text=parsed.reading_text,
        reading_format=parsed.reading_format,
    )
    loc0 = full_proj.located("ord0")
    loc1 = full_proj.located("ord1")
    assert loc0.status == "mapped" and loc0.ranges == ((2, 18),)
    assert loc1.status == "mapped" and loc1.ranges == ((18, 31),)
    assert full_proj.lines[1:18] == full_line_chunks[0].text.split("\n")
    assert full_proj.lines[17:31] == full_line_chunks[1].text.split("\n")


def test_b_p2_16_code_document_longer_fence_and_markdown_not_shifted() -> None:
    # Code containing triple backticks gets a 4-backtick wrapper; still maps cleanly.
    code_with_ticks = "\n".join(['marker = "```"'] * 4)
    parsed = code_document(code_with_ticks, "py")
    assert parsed.reading_text.startswith("````python\n")
    chunk = Chunk(
        chunk_id="c1",
        kb_id="kb1",
        version_id="v1",
        revision_id="r1",
        content_hash="h",
        text='marker = "```"',
        locator=Locator(kind="text_lines", start_line=1, end_line=1),
        ordinal=0,
    )
    loc = locate_chunk(
        chunk, parsed.reading_text.split("\n"), reading_format=parsed.reading_format
    )
    assert loc.status == "mapped"
    assert loc.ranges == ((2, 2),)

    # A Markdown file whose own line 1 is ```python has MARKDOWN_LINES coordinates
    # already including line 1, so it must NOT be shifted by +1.
    md_lines = ["```python", "dup = 1", "dup = 1", "```", ""]
    md_chunk = Chunk(
        chunk_id="m1",
        kb_id="kb1",
        version_id="v1",
        revision_id="r1",
        content_hash="h",
        text="dup = 1",
        locator=Locator(kind="markdown_lines", start_line=2, end_line=2),
        ordinal=0,
    )
    md_loc = locate_chunk(md_chunk, md_lines, reading_format="markdown")
    assert md_loc.status == "mapped"
    assert md_loc.ranges == ((2, 2),)


def test_b_p2_16_plain_txt_containing_fenced_code_block_maps_without_shift() -> None:
    txt = "```python\ndup = 1\ndup = 1\n```"
    revision = Revision(
        revision_id="rev_txt",
        document_id="doc_txt",
        relative_path="snippet.txt",
        normalized_text=txt,
    )
    c2 = Chunk(
        chunk_id="c2",
        kb_id="kb1",
        version_id="v1",
        revision_id="rev_txt",
        content_hash="h2",
        text="dup = 1",
        locator=Locator(kind="text_lines", start_line=2, end_line=2),
        ordinal=0,
    )
    c3 = Chunk(
        chunk_id="c3",
        kb_id="kb1",
        version_id="v1",
        revision_id="rev_txt",
        content_hash="h3",
        text="dup = 1",
        locator=Locator(kind="text_lines", start_line=3, end_line=3),
        ordinal=1,
    )
    inline_c2 = Chunk(
        chunk_id="ic2",
        kb_id="kb1",
        version_id="v1",
        revision_id="rev_txt",
        content_hash="hi2",
        text="dup",
        locator=Locator(kind="text_lines", start_line=2, end_line=2),
        ordinal=2,
    )
    inline_c3 = Chunk(
        chunk_id="ic3",
        kb_id="kb1",
        version_id="v1",
        revision_id="rev_txt",
        content_hash="hi3",
        text="dup",
        locator=Locator(kind="text_lines", start_line=3, end_line=3),
        ordinal=3,
    )

    proj = build_projection(revision, [c2, c3, inline_c2, inline_c3])
    assert proj.reading_format == "text"
    assert proj.basis == "fixed-revision-normalized-text"
    assert proj.located("c2").status == "mapped" and proj.located("c2").ranges == ((2, 2),)
    assert proj.located("c3").status == "mapped" and proj.located("c3").ranges == ((3, 3),)
    assert proj.located("ic2").status == "mapped" and proj.located("ic2").ranges == ((2, 2),)
    assert proj.located("ic3").status == "mapped" and proj.located("ic3").ranges == ((3, 3),)

    sealed_txt_proj = build_projection_from_text(
        revision, [c2, c3], text=txt, reading_format="text"
    )
    assert sealed_txt_proj.reading_format == "text"
    assert sealed_txt_proj.located("c2").ranges == ((2, 2),)
    assert sealed_txt_proj.located("c3").ranges == ((3, 3),)


# -- B-P2-21 (frontmatter closing delimiter, date/datetime fetched_at, trailing spaces) --


@pytest.mark.asyncio
async def test_b_p2_21_frontmatter_indented_dashes_unquoted_dates_and_trailing_spaces() -> None:
    md_with_indented_dashes = (
        "---  \n"
        "title: Release Notes\n"
        "fetched_at: 2026-01-15T12:34:56Z\n"
        "summary: |\n"
        "  line one\n"
        "  ---\n"
        "  ...\n"
        "  line two\n"
        "---  \n"
        "# Heading\n"
        "\n"
        "Body text.\n"
    )
    meta, offset, _lines = split_frontmatter(md_with_indented_dashes)
    assert meta["title"] == "Release Notes"
    assert "line two" in meta["summary"]
    assert offset == 9

    parsed_direct = markdown_document(md_with_indented_dashes)
    assert parsed_direct.metadata["title"] == "Release Notes"
    assert parsed_direct.metadata["fetched_at"] == "2026-01-15T12:34:56+00:00"
    assert parsed_direct.blocks[0].text == "# Heading"
    assert parsed_direct.blocks[0].locator.start_line == 10

    # TextParser must route "---  \n" (trailing spaces) to markdown_document.
    parsed_via_registry = await ParserRegistry().parse(
        "md", io.BytesIO(md_with_indented_dashes.encode("utf-8"))
    )
    assert parsed_via_registry.metadata["title"] == "Release Notes"
    assert parsed_via_registry.metadata["fetched_at"] == "2026-01-15T12:34:56+00:00"
    assert parsed_via_registry.blocks[0].text == "# Heading"

    # Plain ISO date (datetime.date) is also preserved via isoformat().
    date_only = "---\ntitle: Daily\nfetched_at: 2026-02-20\n---\nContent\n"
    parsed_date = markdown_document(date_only)
    assert parsed_date.metadata["fetched_at"] == "2026-02-20"

    # Indented thematic break ("   ---") must NOT be swallowed as YAML frontmatter.
    indented_break = "   ---\ntitle: not frontmatter\n---\n\nBody paragraph.\n"
    indented_meta, indented_offset, _ = split_frontmatter(indented_break)
    assert indented_meta == {}
    assert indented_offset == 0
    parsed_indented = markdown_document(indented_break)
    assert parsed_indented.metadata == {}
    assert any("title: not frontmatter" in block.text for block in parsed_indented.blocks)
    parsed_indented_reg = await ParserRegistry().parse(
        "md", io.BytesIO(indented_break.encode("utf-8"))
    )
    assert parsed_indented_reg.metadata == {}
    assert any("title: not frontmatter" in block.text for block in parsed_indented_reg.blocks)


# -- B-P2-23 (OCR page with non-positive dimensions) ----------------------


@pytest.mark.parametrize(
    "size",
    [(0, 0), (0.0, 200.0), (200.0, 0.0), (-10.0, 100.0), (float("nan"), 100.0)],
)
def test_b_p2_23_render_ocr_page_rejects_non_positive_dimensions(
    size: tuple[float, float],
) -> None:
    class FakePage:
        def __init__(self) -> None:
            self.closed = False

        def get_size(self) -> tuple[float, float]:
            return size

        def close(self) -> None:
            self.closed = True

    page = FakePage()
    with pytest.raises(ParseFailure) as excinfo:
        _render_ocr_page(page)  # type: ignore[arg-type]
    assert excinfo.value.code == "OCR_RENDER_FAILED"
    assert "non-positive dimensions" in excinfo.value.message
    assert page.closed is True
