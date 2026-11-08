"""A1 SDK/CLI edges: file collection, local path escapes and CLI flag errors."""

from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from qa_cli.main import app as cli_app
from qa_client import Client, QAError
from qa_client.files import collect_upload, upload_directory


def test_collect_upload_filters_and_reports_missing_selection(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "sub" / "b.txt").write_text("bb", encoding="utf-8")
    manifest = collect_upload(tmp_path)
    assert [item["relative_path"] for item in manifest] == ["a.txt", "sub/b.txt"]
    assert manifest[1]["size"] == 2
    assert manifest[0]["digest"] == hashlib.sha256(b"a").hexdigest()
    selected = collect_upload(tmp_path, ["sub/b.txt"])
    assert [item["relative_path"] for item in selected] == ["sub/b.txt"]
    with pytest.raises(ValueError, match="were not found"):
        collect_upload(tmp_path, ["missing.txt"])


def test_collect_upload_rejects_a_file_and_a_symlink(tmp_path: Path) -> None:
    file = tmp_path / "a.txt"
    file.write_text("a", encoding="utf-8")
    with pytest.raises(ValueError, match="must be a directory"):
        collect_upload(file)
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(file)
    except OSError:
        pytest.skip("creating symlinks requires unavailable privileges")
    with pytest.raises(ValueError, match="symlink"):
        collect_upload(tmp_path)


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        if request.url.path == "/v1/uploads":
            return httpx.Response(200, json={"batch_id": "batch-1"})
        if request.url.path.endswith("/complete"):
            return httpx.Response(200, json={"source_id": "src"})
        return httpx.Response(200, json={"preview_hash": "h", "job_id": "job-1"})


def test_upload_directory_rejects_invalid_selection_before_any_request(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    recorder = _Recorder()
    with Client(
        "http://test", transport=httpx.MockTransport(recorder.handler)
    ) as client:
        with pytest.raises(ValueError, match="source_id"):
            upload_directory(client, tmp_path, source_id="")
        with pytest.raises(ValueError, match="list of paths"):
            upload_directory(client, tmp_path, {"relative_paths": "a.txt"}, source_id="s")
        with pytest.raises(ValueError, match="relative_paths only"):
            upload_directory(
                client, tmp_path, {"include_globs": ["*.txt"]}, source_id="s"
            )
    assert recorder.calls == []


def test_upload_directory_uploads_then_previews_and_applies(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    recorder = _Recorder()
    with Client(
        "http://test", transport=httpx.MockTransport(recorder.handler)
    ) as client:
        result = upload_directory(client, tmp_path, source_id="s", kb_id="kb1")
    assert result["job_id"] == "job-1"
    assert result["manifest"] == {"source_id": "src"}
    paths = [path for _method, path in recorder.calls]
    assert paths[0] == "/v1/uploads"
    assert paths[1] == "/v1/uploads/batch-1/files"
    assert "/v1/kbs/kb1/imports/preview" in paths
    assert paths[-1] == "/v1/kbs/kb1/imports"


def test_upload_directory_refuses_a_batch_without_an_id(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    with Client(
        "http://test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
    ) as client:
        with pytest.raises(RuntimeError, match="not accepted"):
            upload_directory(client, tmp_path, source_id="s")


def test_client_rejects_a_non_json_error_page_without_leaking_html() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            502,
            content=b"<html>bad gateway</html>",
            headers={"content-type": "text/html"},
        )

    with Client("http://test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(QAError) as error:
            client.list_kbs()
    assert error.value.status == 502
    assert "<html>" not in str(error.value)
    assert "unrecognized error payload" in str(error.value)


def test_cli_rejects_conflicting_selection_flags() -> None:
    runner = CliRunner()
    result = runner.invoke(cli_app, ["search", "q", "--kb", "kb1", "--auto"])
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output


def test_cli_selection_parses_pinned_versions_and_auto_candidates() -> None:
    from qa_cli.main import _selection

    assert _selection(["kb1", "kb2@v2"], False, None, None) == {
        "mode": "explicit",
        "targets": [{"kb_id": "kb1"}, {"kb_id": "kb2", "version_id": "v2"}],
    }
    assert _selection(None, True, ["kb1"], 2) == {
        "mode": "auto",
        "candidate_kb_ids": ["kb1"],
        "max_kbs": 2,
    }
    assert _selection(None, False, None, None) is None


def test_cli_reports_api_failures_with_a_nonzero_exit(monkeypatch, capsys) -> None:
    from qa_cli.main import main

    class Failing:
        def list_kbs(self):
            raise QAError("PROVIDER_UNAVAILABLE", "database down", status=503)

    monkeypatch.setattr("qa_cli.main._client", lambda ctx: Failing())
    with pytest.raises(SystemExit) as exit_info:
        main(["kb", "list"])
    assert exit_info.value.code == 1
    captured = capsys.readouterr()
    assert "database down" in captured.err
    assert "PROVIDER_UNAVAILABLE" in captured.err
