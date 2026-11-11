"""Local trace inspection never migrates a DB or reads paths outside trace storage."""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest
from scripts.answer_trace import main, read_trace

from qa_infrastructure.sqlite import SQLiteStore
from qa_infrastructure.tracing import AnswerTraceRecorder


def test_readonly_trace_export_cannot_create_missing_database(tmp_path):
    before = set(tmp_path.iterdir())
    with pytest.raises(sqlite3.Error):
        read_trace(tmp_path, "missing")
    assert not (tmp_path / "qa.sqlite3").exists()
    assert set(tmp_path.iterdir()) == before


def test_trace_export_defaults_to_metadata_and_explicitly_reads_local_payload(tmp_path, capsys):
    asyncio.run(SQLiteStore(tmp_path / "qa.sqlite3").migrate("head"))
    recorder = AnswerTraceRecorder(tmp_path, "local", "test-launch")
    store = SQLiteStore(tmp_path / "qa.sqlite3")

    async def record():
        await store.open()
        recorder.store = store
        await recorder.record(answer_id="answer1", stage="model.call.started",
                              payload={"prompt": "private corpus content"})
        await store.close()

    asyncio.run(record())
    # Metadata-only export does not copy model inputs.
    assert main(["answer1", "--data-dir", str(tmp_path)]) == 0
    public = capsys.readouterr().out
    assert "private corpus content" not in public
    assert len(json.loads(public)) == 1
    full = read_trace(tmp_path, "answer1", include_payload=True)
    assert full[0]["payload"]["payload"]["prompt"] == "private corpus content"
    assert read_trace(tmp_path, "other") == []

    # Even a tampered index cannot make the export read another local file.
    secret = tmp_path / "unrelated.json"
    secret.write_text('{"outside":"do not read"}', encoding="utf-8")
    with sqlite3.connect(tmp_path / "qa.sqlite3") as connection:
        connection.execute("UPDATE answer_traces SET payload_path = ?", (str(secret),))
    denied = read_trace(tmp_path, "answer1", include_payload=True)
    assert denied[0]["payload_error"] == "ValueError"
    assert "payload" not in denied[0]
