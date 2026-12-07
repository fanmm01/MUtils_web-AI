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
    csv = await parser.parse("csv", io.BytesIO(b'name,notes\nAlpha,"one\ntwo"\nBeta,three\n'))
    assert csv.blocks[0].heading == "name | notes"
    assert (csv.blocks[0].locator.start_line, csv.blocks[0].locator.end_line) == (2, 4)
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
