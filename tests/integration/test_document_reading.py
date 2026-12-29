"""Document-list reading previews stay pinned to the revision the list showed."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kb_management.reading import build_projection, locate_chunk
from qa_contracts.answers import Hit
from qa_contracts.errors import PermissionDenied
from qa_contracts.knowledge import Chunk, ContentKind, Locator, Revision
from qa_contracts.operations import AccessScope
from qa_contracts.selection import PinnedKBTarget, ResolvedScope
from qa_infrastructure.snapshots import PublishedRevisionEvidenceReader
from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import ChunkingSettings, Settings
from qa_service.worker import run_once


@pytest.fixture()
def api(tmp_path: Path):
    data_dir = tmp_path / "data"
    asyncio.run(SQLiteStore(data_dir / "qa.sqlite3").migrate("head"))
    app = create_app(
        Settings(
            mode="operational",
            data_dir=data_dir,
            organized_answers=True,
            debug_trace="off",
            chunking=ChunkingSettings(target_tokens=120, overlap_tokens=20),
            source_roots={"test": tmp_path / "source"},
        )
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        kb = client.post("/v1/kbs", json={"name": "阅读"}).json()
        document = client.post(
            f"/v1/kbs/{kb['kb_id']}/documents",
            json={
                "kb_id": kb["kb_id"],
                "title": "长文.md",
                "text": "# 标题\n\n第一段。\n\n第二段含有重要数字 15。\n\n结尾。",
                "relative_path": "notes/long.md",
            },
        )
        assert document.status_code == 202, document.text
        docs = client.get(f"/v1/kbs/{kb['kb_id']}/documents").json()["items"]
        doc = docs[0]
        yield client, kb, doc


def test_preview_and_reader_use_the_explicit_revision(api):
    client, kb, doc = api
    revision_id = doc["latest_revision_id"]
    preview = client.get(
        f"/v1/documents/{doc['document_id']}/preview",
        params={"revision_id": revision_id},
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["revision_id"] == revision_id
    assert body["context"]["status"] == "mapped"
    lines = [
        line for window in body["context"]["windows"] for line in window["lines"]
    ]
    assert any("第一段" in line["text"] for line in lines)
    assert body["document_path"].endswith(
        f"/v1/documents/{doc['document_id']}/read?revision_id={revision_id}"
    )

    page = client.get(
        f"/v1/documents/{doc['document_id']}/read",
        params={"revision_id": revision_id},
    )
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert page.headers["cache-control"] == "private, no-store"
    assert "<h1>标题</h1>" in page.text
    assert "第二段" in page.text


def test_unknown_revision_and_missing_parameter_are_rejected(api):
    client, _kb, doc = api
    missing = client.get(f"/v1/documents/{doc['document_id']}/preview")
    assert missing.status_code == 422
    unknown = client.get(
        f"/v1/documents/{doc['document_id']}/preview",
        params={"revision_id": "rev_missing"},
    )
    assert unknown.status_code == 404
    read_missing = client.get(f"/v1/documents/{doc['document_id']}/read")
    assert read_missing.status_code == 422


def test_editing_the_document_does_not_change_an_old_reading_link(api):
    client, kb, doc = api
    old_revision = doc["latest_revision_id"]
    old_page = client.get(
        f"/v1/documents/{doc['document_id']}/read",
        params={"revision_id": old_revision},
    )
    assert old_page.status_code == 200

    edited = client.patch(
        f"/v1/documents/{doc['document_id']}",
        json={
            "kb_id": kb["kb_id"],
            "title": "长文.md",
            "text": "# 标题\n\n已被修改。\n",
            "expected_revision_id": old_revision,
        },
    )
    assert edited.status_code == 200, edited.text

    after = client.get(
        f"/v1/documents/{doc['document_id']}/read",
        params={"revision_id": old_revision},
    )
    assert after.status_code == 200
    assert "第一段" in after.text
    assert "已被修改" not in after.text


def test_partial_lines_need_one_occurrence_or_a_verified_line_hint():
    locator = Locator(kind="markdown_lines")
    chunk = Chunk(
        chunk_id="c", kb_id="kb", version_id="v", revision_id="r", content_hash="hash",
        text="句尾片段\n下一行完整\n末行", locator=locator, ordinal=0,
    )
    lines = ["第一句尾片段", "下一行完整", "末行后还有说明"]
    assert locate_chunk(chunk, lines).ranges == ((1, 3),)
    repeated = [*lines, "分隔", *lines]
    assert locate_chunk(chunk, repeated).status == "ambiguous"
    located = chunk.model_copy(update={
        "locator": locator.model_copy(update={"start_line": 5, "end_line": 7}),
    })
    assert locate_chunk(located, repeated).ranges == ((5, 7),)


def test_table_row_locating_supports_deep_rows_and_flags_duplicates():
    lines = [
        "参数\t默认值",
        "alpha\t1",
        "beta\t2",
        "gamma\t3",
        "delta\t4",
        "epsilon\t5",
        "",
        "说明段落",
    ]
    deep_chunk = Chunk(
        chunk_id="t1", kb_id="kb", version_id="v", revision_id="r", content_hash="h",
        text="参数\t默认值\nepsilon\t5",
        locator=Locator(kind="excel_range", sheet="S", cell_range="A1:B1,A6:B6"),
        ordinal=4,
    )
    loc = locate_chunk(deep_chunk, lines)
    assert loc.status == "mapped"
    assert loc.ranges == ((1, 1), (6, 6))

    dup_lines = [*lines, "", "参数\t默认值", "epsilon\t5"]
    dup_loc = locate_chunk(deep_chunk, dup_lines)
    assert dup_loc.status == "ambiguous"


def test_markdown_expansion_stops_at_repeated_heading_and_respects_grants(api, tmp_path):
    client, kb, _ = api
    root = tmp_path / "source"
    root.mkdir()
    (root / "section.md").write_text(
        "## 配置\n\n```text\nCODE-17\n```\n\n## 配置\n\n另一节使用 CODE-90。",
        encoding="utf-8",
    )
    kb_id = kb["kb_id"]
    source = client.post(
        f"/v1/kbs/{kb_id}/sources",
        json={
            "kb_id": kb_id, "source_id": "section", "kind": "local_root",
            "root_id": "test", "display_name": "章节", "revision": "initial",
        },
    )
    assert source.status_code == 201, source.text
    body = {"kb_id": kb_id, "source_id": "section"}
    preview = client.post(f"/v1/kbs/{kb_id}/imports/preview", json=body)
    assert preview.status_code == 202, preview.text
    queued = client.post(
        f"/v1/kbs/{kb_id}/imports",
        json={**body, "expected_preview_hash": preview.json()["preview_hash"]},
    )
    assert queued.status_code == 202, queued.text
    assert client.portal is not None
    container = client.app.state.container
    assert client.portal.call(run_once, container) == queued.json()["job_id"]
    active = client.get(f"/v1/kbs/{kb['kb_id']}").json()["active_version_id"]
    chunks = client.portal.call(container.snapshot_files.load_all_chunks, kb["kb_id"], active)
    headings = sorted(
        (chunk for chunk in chunks if chunk.text == "## 配置"), key=lambda row: row.ordinal
    )
    assert len(headings) == 2
    anchor = Hit.model_validate({
        **headings[0].model_dump(exclude={"ordinal"}), "score": 1.0,
    })
    scope = ResolvedScope(
        scope_id="answer-scope",
        targets=[PinnedKBTarget(kb_id=kb["kb_id"], version_id=active)],
    )
    evidence = PublishedRevisionEvidenceReader(container.snapshot_reader)
    access = AccessScope(principal_id="operator", kb_ids=[kb["kb_id"]])
    neighbors = client.portal.call(evidence.load_markdown_neighbors, [anchor], scope, access)
    assert len(neighbors[anchor.chunk_id]) == 1
    assert "CODE-17" in neighbors[anchor.chunk_id][0].text
    with pytest.raises(PermissionDenied):
        client.portal.call(
            evidence.load_markdown_neighbors, [anchor], scope, AccessScope(principal_id="guest")
        )


def test_build_projection_locates_chunks_lazily():
    lines = [f"主题 {i}：唯一条目内容 #{i}" for i in range(1, 2001)]
    revision = Revision(
        revision_id="rev_large",
        document_id="doc_large",
        content_kind=ContentKind.DOCUMENT,
        normalized_text="\n".join(lines),
        relative_path="manual.chm",
    )
    chunks = [
        Chunk(
            chunk_id=f"c_{i}",
            kb_id="kb_large",
            version_id="v1",
            revision_id="rev_large",
            content_hash="h",
            text=line,
            locator=Locator(kind="help_topic", page=i),
            ordinal=i - 1,
        )
        for i, line in enumerate(lines, start=1)
    ]
    projection = build_projection(revision, chunks)
    # Building the projection must not eagerly scan every chunk.
    assert projection.locations == {}
    loc = projection.located("c_1500")
    assert loc.status == "mapped"
    assert loc.ranges == ((1500, 1500),)
    assert list(projection.locations) == ["c_1500"]
    assert projection.located("missing_chunk").status == "unavailable"


def test_table_immediately_after_heading_without_blank_line_maps_accurately():
    lines = [
        "# 配置参数",
        "参数\t默认值",
        "host\t127.0.0.1",
        "port\t8000",
    ]
    chunk = Chunk(
        chunk_id="t_adj",
        kb_id="kb",
        version_id="v",
        revision_id="r",
        content_hash="h",
        text="参数\t默认值\nport\t8000",
        locator=Locator(kind="html_table", table=0),
        ordinal=1,
    )
    loc = locate_chunk(chunk, lines)
    assert loc.status == "mapped"
    assert loc.ranges == ((2, 2), (4, 4))


def test_inline_match_rejects_whitespace_only_and_requires_blank_boundaries():
    lines = ["alpha", "beta", "", "gamma"]
    blank_chunk = Chunk(
        chunk_id="w1",
        kb_id="kb",
        version_id="v",
        revision_id="r",
        content_hash="h",
        text="   \t  ",
        locator=Locator(kind="text_lines"),
        ordinal=0,
    )
    assert locate_chunk(blank_chunk, lines).status == "unavailable"

    from kb_management.reading import _find_inline_matches

    assert _find_inline_matches(lines, "   ") == []
    # Leading blank boundary line must only match the actual blank line (line 3), not line 1.
    assert _find_inline_matches(lines, "\ngamma") == [(3, 4)]
    # Trailing blank boundary line must only match the actual blank line (line 3).
    assert _find_inline_matches(lines, "beta\n") == [(2, 3)]


def test_word_table_single_header_uses_docloc_projection_without_false_ambiguous():
    import docloc

    doc = docloc.ParsedDocument(
        blocks=[
            docloc.ParsedBlock(
                text="Label",
                locator=docloc.Locator(kind=docloc.LocatorKind.WORD_PARAGRAPH, paragraph=0),
            ),
            docloc.ParsedBlock(
                text="Label",
                locator=docloc.Locator(kind=docloc.LocatorKind.WORD_TABLE, table=0),
                rows=(docloc.TableRow(row_number=1, cells=("Label",)),),
            ),
        ],
        format="docx",
    )
    docloc_proj = docloc.build_reading_projection(doc)
    # Legacy contract convention stores WORD_TABLE index in paragraph.
    chunk = Chunk(
        chunk_id="wt0",
        kb_id="kb",
        version_id="v",
        revision_id="r",
        content_hash="h",
        text="Label",
        locator=Locator(kind="word_table", paragraph=0),
        ordinal=1,
    )
    loc = locate_chunk(chunk, list(docloc_proj.lines), docloc_projection=docloc_proj)
    assert loc.status == "mapped"
    assert loc.ranges == ((3, 3),)


def test_markdown_suffixes_and_stored_document_end_line():
    from kb_management.indexing import _stored_document
    from kb_management.reading import projection_format

    for ext, expected in (
        ("a.md", "markdown"),
        ("b.markdown", "markdown"),
        ("c.mdown", "text"),
        ("d.mkd", "text"),
    ):
        rev = Revision(
            revision_id="r", document_id="d", relative_path=ext, normalized_text="x"
        )
        assert projection_format(rev) == expected

    multi = Revision(
        revision_id="r_multi",
        document_id="doc_plain",
        relative_path="notes.txt",
        normalized_text="line 1\nline 2\nline 3",
    )
    parsed = _stored_document(multi)
    assert parsed.blocks[0].locator.start_line == 1
    assert parsed.blocks[0].locator.end_line == 3
