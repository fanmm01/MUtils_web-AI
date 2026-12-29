import asyncio
import io
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from pptx import Presentation
from typer.testing import CliRunner

from kb_management.parsers import ParserRegistry
from qa_cli.main import app as cli
from qa_cli.watch import WatchRoot, parse_roots, scan, sync_root
from qa_client import Client, QAError
from qa_contracts.errors import ValidationFailed
from qa_infrastructure.sqlite import SQLiteStore
from qa_infrastructure.web_fetch import canonical_url, fetch_public_html
from qa_service.app import create_app
from qa_service.container import build_container
from qa_service.settings import load_settings
from qa_service.worker import run_once


@pytest.mark.asyncio
async def test_formats_preserve_source_coordinates():
    parser = ParserRegistry()
    fence = chr(96) * 3
    markdown = (
        "---\ntitle: Handbook\ntags: [notes, mutils]\n---\n"
        "# Intro\nSee [[page|the guide]].\n" + fence + "\n[[literal]]\n" + fence + "\n"
    )
    parsed = await parser.parse("md", io.BytesIO(markdown.encode()))
    assert parsed.metadata == {"title": "Handbook", "tags": ["notes", "mutils"]}
    assert parsed.blocks[0].locator.start_line == 5
    assert "See the guide." in parsed.reading_text
    assert "[[literal]]" in parsed.reading_text
    csv = await parser.parse(
        "csv", io.BytesIO(b'name,notes\nAlpha,"one\ntwo"\nBeta,three\n'), source_name="items.csv"
    )
    assert csv.blocks[0].locator.kind == "excel_range"
    assert csv.blocks[0].locator.sheet == "items"
    assert csv.blocks[0].locator.cell_range == "A1:B2,A4:B4"
    assert csv.blocks[0].rows is not None and len(csv.blocks[0].rows) == 3
    code = await parser.parse("py", io.BytesIO(b"def add(a, b):\n    return a + b"))
    assert code.blocks[0].locator.start_line == 1
    assert code.reading_text.startswith(fence + "python\n")

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "Overview"
    slide.placeholders[1].text = "Main idea"
    slide.notes_slide.notes_text_frame.text = "Speaker note"
    store = io.BytesIO()
    presentation.save(store)
    store.seek(0)
    pptx = await parser.parse("pptx", store)
    assert pptx.blocks[0].locator.page == 1
    assert pptx.blocks[0].locator.kind == "slide_page"
    assert "Speaker note" in pptx.blocks[0].text


@pytest.mark.asyncio
async def test_fetch_refuses_private_addresses():
    with pytest.raises(ValidationFailed, match="validation failed"):
        await fetch_public_html(canonical_url("http://127.0.0.1/example"))


@pytest.fixture
def live_app(tmp_path):
    data = tmp_path / "data"
    asyncio.run(SQLiteStore(data / "qa.sqlite3").migrate("head"))
    settings = load_settings({
        "QA_MODE": "operational", "QA_DATA_DIR": str(data),
        "QA_CHUNK_TARGET_TOKENS": "120", "QA_CHUNK_OVERLAP_TOKENS": "20",
    })
    with TestClient(create_app(settings)) as http:
        def transport(request):
            response = http.request(
                request.method, str(request.url), content=request.content, headers=request.headers
            )
            return httpx.Response(
                response.status_code, headers=response.headers, content=response.content,
            )
        with Client("http://testserver", transport=httpx.MockTransport(transport)) as sdk:
            yield sdk, settings


def test_url_reimport_reuses_document_and_revision(live_app, monkeypatch):
    sdk, _ = live_app
    kb = sdk.create_kb({"name": "web clips"})["kb_id"]
    body = "A design note explains that the quote belongs to a fixed published revision."
    html = (
        "<html><head><title>Design note</title></head><body><article><h1>Design note</h1>"
        f"<p>{body}</p><p>{body}</p><p>{body}</p></article></body></html>"
    )

    async def fetch(url):
        return url, html.encode()

    monkeypatch.setattr("qa_infrastructure.web_fetch.fetch_public_html", fetch)
    initial = sdk.import_url(kb, "https://example.com/notes#one")
    second = sdk.import_url(kb, "https://example.com/notes#two")
    assert initial == second
    doc = sdk.get_document(initial["document_id"])
    assert "source_url: https://example.com/notes" in doc["revision"]["normalized_text"]
    assert "fetched_at:" in doc["revision"]["normalized_text"]
    html = html.replace("fixed published revision", "pinned snapshot")
    third = sdk.import_url(kb, "https://example.com/notes")
    assert third["document_id"] == initial["document_id"]
    assert third["version_id"] != initial["version_id"]
    assert "fixed published revision" in sdk.get_document_markdown(
        initial["document_id"], doc["revision"]["revision_id"],
    )
    assert len(sdk.list_documents(kb)["items"]) == 1


def test_watched_delta_publishes_rename_and_does_not_delete_manual_edits(live_app, tmp_path):
    sdk, settings = live_app
    kb = sdk.create_kb({"name": "vault"})["kb_id"]
    root = tmp_path / "notes"
    root.mkdir()
    (root / ".git").mkdir()
    (root / ".git" / "ignore.md").write_text("ignored", encoding="utf-8")
    (root / "old.md").write_text(
        "# Important\nThe assembly sequence is retained.", encoding="utf-8",
    )
    config = tmp_path / "watch.json"
    config.write_text(json.dumps({"roots": [{"kb_id": kb, "path": "notes"}]}), encoding="utf-8")
    assert parse_roots(config, None, None, 3.0) == [WatchRoot(kb, root, 3.0)]
    item = WatchRoot(kb, root, 3.0)
    assert list(scan(root, {"md"})) == ["old.md"]

    def finish(job_id):
        assert job_id is not None
        async def process():
            worker = build_container(settings)
            try:
                assert await run_once(worker) == job_id
            finally:
                if worker.store is not None:
                    await worker.store.close()
        asyncio.run(process())
        job = sdk.get_job(job_id)
        assert job["state"] == "succeeded", job

    finish(sync_root(sdk, item))
    assert sync_root(sdk, item) is None
    (root / "old.md").rename(root / "new.md")
    finish(sync_root(sdk, item))
    assert set(sdk.get_watch_state(item.source_id)["digests"]) == {"new.md"}
    docs = sdk.list_documents(kb)["items"]
    assert [doc["title"] for doc in docs] == ["new.md"]
    (root / "new.md").unlink()
    finish(sync_root(sdk, item))
    assert sdk.list_documents(kb)["items"] == []
    (root / "new.md").write_text("A renewed note", encoding="utf-8")
    finish(sync_root(sdk, item))
    doc = sdk.list_documents(kb)["items"][0]
    sdk.update_document(doc["document_id"], {
        "kb_id": kb, "title": doc["title"], "text": "manual edit",
        "expected_revision_id": doc["latest_revision_id"],
    })
    (root / "new.md").unlink()
    with pytest.raises(QAError) as error:
        sync_root(sdk, item)
    assert error.value.status == 409
    assert sdk.list_documents(kb)["items"][0]["document_id"] == doc["document_id"]


def test_watch_and_ingest_url_support_the_documented_positional_forms(tmp_path, monkeypatch):
    runner = CliRunner()
    seen = []

    class ClientStub:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def import_url(self, kb_id, url):
            seen.append((kb_id, url))
            return {"kb_id": kb_id}

    monkeypatch.setattr("qa_cli.main._client", lambda context: ClientStub())
    monkeypatch.setattr("qa_cli.watch.run_watch", lambda client, roots: seen.extend(roots))
    watch_result = runner.invoke(cli, ["watch", "kb1", str(tmp_path), "--debounce", "0.5"])
    assert watch_result.exit_code == 0, watch_result.output
    assert seen.pop() == WatchRoot("kb1", tmp_path.resolve(), 0.5)
    ingest_result = runner.invoke(cli, ["ingest-url", "kb1", "https://example.com"])
    assert ingest_result.exit_code == 0, ingest_result.output
    assert seen == [("kb1", "https://example.com")]


def test_import_url_html_fallback_strips_boilerplate_and_preserves_markdown(
    live_app, monkeypatch
):
    sdk, _ = live_app
    kb = sdk.create_kb({"name": "fallback clips"})["kb_id"]
    monkeypatch.setattr("kb_management.personal_formats.extract_article", lambda *_args: None)

    boilerplate = (
        b"<html><head><title>Nav Only</title></head><body>"
        b"<nav>Menu</nav><header>Banner</header><aside>Ads</aside>"
        b"<form><input name='q'/></form><script>alert(1)</script>"
        b"<style>body{}</style><noscript>JS</noscript><svg><text>Logo</text></svg>"
        b"<footer>Copyright</footer></body></html>"
    )

    async def fetch_boilerplate(url):
        return url, boilerplate

    monkeypatch.setattr("qa_infrastructure.web_fetch.fetch_public_html", fetch_boilerplate)
    with pytest.raises(QAError) as exc:
        sdk.import_url(kb, "https://example.com/empty")
    assert exc.value.status == 503
    assert "no article could be extracted from the page" in exc.value.message

    article_html = (
        b"<html><head><title>Spec Page</title></head><body>"
        b"<nav>Ignore nav</nav><header>Ignore site banner</header>"
        b"<main><h1>API Spec</h1><p>Body paragraph.</p>"
        b"<table><tr><th>Key</th><th>Value</th></tr>"
        b"<tr><td>timeout</td><td>30</td></tr></table></main>"
        b"<footer>Ignore footer</footer></body></html>"
    )

    async def fetch_article(url):
        return url, article_html

    monkeypatch.setattr("qa_infrastructure.web_fetch.fetch_public_html", fetch_article)
    receipt = sdk.import_url(kb, "https://example.com/spec")
    doc = sdk.get_document(receipt["document_id"])
    text = doc["revision"]["normalized_text"]
    assert "# API Spec" in text
    assert "| Key | Value |" in text
    assert "| --- | --- |" in text
    assert "| timeout | 30 |" in text
    assert "Ignore nav" not in text
    assert "Ignore footer" not in text
    assert "Key\tValue" not in text

    async def fetch_invalid_utf16_bom(url):
        return url, b"\xff\xfe\x00"

    monkeypatch.setattr(
        "qa_infrastructure.web_fetch.fetch_public_html", fetch_invalid_utf16_bom
    )
    with pytest.raises(QAError) as exc_bom:
        sdk.import_url(kb, "https://example.com/bad-bom")
    assert exc_bom.value.status == 503
    assert "no article could be extracted from the page" in exc_bom.value.message

    empty_article_html = (
        b"<html><svg><title>Icon Title</title></svg>"
        b"<head><title>Real Page Title</title></head><body>"
        b"<article><nav>Empty</nav></article>"
        b"<main><p>Real content</p></main>"
        b"<footer>Ignore footer</footer></body></html>"
    )

    async def fetch_empty_article(url):
        return url, empty_article_html

    monkeypatch.setattr(
        "qa_infrastructure.web_fetch.fetch_public_html", fetch_empty_article
    )
    fallback_receipt = sdk.import_url(kb, "https://example.com/empty-article")
    fallback_doc = sdk.get_document(fallback_receipt["document_id"])
    assert fallback_doc["document"]["title"] == "Real Page Title"
    fallback_text = fallback_doc["revision"]["normalized_text"]
    assert "Real content" in fallback_text
    assert "Empty" not in fallback_text
    assert "Ignore footer" not in fallback_text


def test_cli_describe_locator_covers_all_kinds_and_one_based_indices():
    from qa_cli.main import _describe_locator

    cases = [
        (None, "未提供"),
        ({"kind": "pdf_page", "page": 3}, "第 3 页"),
        ({"kind": "markdown_lines", "start_line": 2, "end_line": 5}, "第 2–5 行"),
        ({"kind": "text_lines", "start_line": 4, "end_line": 4}, "第 4 行"),
        ({"kind": "word_paragraph", "paragraph": 0}, "第 1 段"),
        ({"kind": "word_table", "paragraph": 1, "heading": "参数"}, "参数 · 表格 2"),
        ({"kind": "word_table", "table": 0, "heading": "table 1"}, "Word 表格 1"),
        ({"kind": "word_table", "heading": "table 1"}, "Word 表格"),
        ({"kind": "word_table", "heading": "参数"}, "参数"),
        ({"kind": "excel_range", "sheet": "S1", "cell_range": "A1:B2"}, "S1 · A1:B2"),
        ({"kind": "slide_page", "page": 2}, "第 2 页幻灯片"),
        (
            {"kind": "slide_table", "page": 2, "table": 0, "heading": "规格"},
            "第 2 页幻灯片 · 表格 1 · 规格",
        ),
        ({"kind": "slide_table", "page": 2, "heading": "table 1"}, "第 2 页幻灯片"),
        ({"kind": "slide_table", "heading": "table 1"}, "幻灯片表格"),
        ({"kind": "html_block", "paragraph": 0}, "HTML 第 1 段"),
        ({"kind": "html_table", "table": 1, "heading": "Table 2"}, "HTML 表格 2"),
        ({"kind": "html_table", "heading": "table 1"}, "HTML 表格"),
        ({"kind": "epub_section", "page": 3, "paragraph": 0}, "第 3 章 · 第 1 段"),
        (
            {"kind": "epub_table", "page": 3, "table": 0, "heading": "目录表"},
            "第 3 章 · 表格 1 · 目录表",
        ),
        ({"kind": "epub_table", "page": 3, "heading": "table 1"}, "第 3 章"),
        ({"kind": "epub_table", "heading": "table 1"}, "电子书表格"),
        ({"kind": "help_topic", "page": 4, "paragraph": 1}, "帮助主题 4 · 第 2 段"),
        (
            {"kind": "help_table", "page": 4, "table": 0, "heading": "错误码"},
            "帮助主题 4 · 表格 1 · 错误码",
        ),
        ({"kind": "help_table", "page": 4, "heading": "table 1"}, "帮助主题 4"),
        ({"kind": "help_table", "heading": "table 1"}, "帮助表格"),
        ({"kind": "qa_fields"}, "问答条目"),
    ]
    for locator, expected in cases:
        assert _describe_locator(locator) == expected
