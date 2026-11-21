"""Document-list reading previews stay pinned to the revision the list showed."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kb_management.reading import locate_chunk
from qa_contracts.answers import Hit
from qa_contracts.errors import PermissionDenied
from qa_contracts.knowledge import Chunk, Locator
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
