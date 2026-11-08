"""P4-A1: exercise every SDK surface against a recording transport.

The SDK is deliberately thin, so its correctness is the HTTP contract it emits:
method, path, query and headers. This table-driven test covers each public
method without duplicating server business rules in the client.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from qa_client import Client, QAError


class Recorder:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/events"):
            if "text/event-stream" in (request.headers.get("Accept") or ""):
                body = b"id: 1\nevent: answer.completed\ndata: {}\n\n"
                return httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, content=body
                )
            return httpx.Response(200, json=[])
        return httpx.Response(
            200,
            json={"ok": True, "method": request.method, "path": request.url.path},
            headers={"X-Request-ID": "req-sdk"},
        )

    def client(self) -> Client:
        return Client("http://127.0.0.1:8000", credential="token-1",
                      transport=httpx.MockTransport(self.handler))


def test_every_sdk_method_emits_its_http_contract() -> None:
    recorder = Recorder()
    with recorder.client() as sdk:
        calls: list[tuple[str, str, Any]] = [
            ("GET", "/healthz", lambda: sdk.health()),
            ("GET", "/readyz", lambda: sdk.readiness()),
            ("GET", "/v1/capabilities", lambda: sdk.capabilities()),
            ("POST", "/v1/kbs", lambda: sdk.create_kb({"name": "k"})),
            ("GET", "/v1/kbs", lambda: sdk.list_kbs()),
            ("GET", "/v1/kbs/kb1", lambda: sdk.get_kb("kb1")),
            ("PATCH", "/v1/kbs/kb1", lambda: sdk.update_kb("kb1", {"name": "n"})),
            ("DELETE", "/v1/kbs/kb1", lambda: sdk.delete_kb("kb1", "etag")),
            ("POST", "/v1/kbs/kb1/documents", lambda: sdk.create_document("kb1", {"title": "t"})),
            ("GET", "/v1/kbs/kb1/documents", lambda: sdk.list_documents("kb1")),
            ("GET", "/v1/documents/doc1", lambda: sdk.get_document("doc1", "rev1")),
            ("PATCH", "/v1/documents/doc1", lambda: sdk.update_document("doc1", {})),
            ("DELETE", "/v1/documents/doc1", lambda: sdk.delete_document("doc1", "rev1")),
            ("POST", "/v1/kbs/kb1/qa-pairs", lambda: sdk.create_qa("kb1", {"q": 1})),
            ("GET", "/v1/kbs/kb1/qa-pairs", lambda: sdk.list_qa("kb1")),
            ("POST", "/v1/uploads", lambda: sdk.begin_upload({"files": []})),
            ("POST", "/v1/uploads/b1/complete", lambda: sdk.complete_upload("b1")),
            ("POST", "/v1/kbs/kb1/imports/preview", lambda: sdk.preview_import("kb1", {})),
            ("POST", "/v1/kbs/kb1/imports", lambda: sdk.import_documents("kb1", {})),
            ("POST", "/v1/sources/s1/sync", lambda: sdk.sync_source("s1", {})),
            ("POST", "/v1/kbs/kb1/sources", lambda: sdk.create_source("kb1", {})),
            ("GET", "/v1/kbs/kb1/sources", lambda: sdk.list_sources("kb1")),
            ("GET", "/v1/sources/s1", lambda: sdk.get_source("s1")),
            ("GET", "/v1/source-roots", lambda: sdk.list_roots()),
            ("POST", "/v1/source-roots/r1/scan", lambda: sdk.scan_root("r1")),
            ("GET", "/v1/kbs/kb1/versions", lambda: sdk.list_versions("kb1")),
            ("GET", "/v1/versions/v1", lambda: sdk.get_version("v1")),
            ("GET", "/v1/kbs/kb1/version-diff", lambda: sdk.version_diff("kb1", "a", "b")),
            ("POST", "/v1/versions/v1/publish", lambda: sdk.publish_version("v1", {})),
            ("POST", "/v1/kbs/kb1/rollback", lambda: sdk.rollback("kb1", {})),
            ("POST", "/v1/search", lambda: sdk.search("q")),
            ("POST", "/v1/ask", lambda: sdk.ask("q")),
            ("POST", "/v1/sessions", lambda: sdk.create_session()),
            ("POST", "/v1/sessions/s1/answers", lambda: sdk.submit_answer("s1", "q")),
            ("GET", "/v1/answers/a1", lambda: sdk.get_answer("a1")),
            ("POST", "/v1/answers/a1/cancel", lambda: sdk.cancel_answer("a1")),
            ("GET", "/v1/answers/a1/citations/c1", lambda: sdk.get_citation("a1", "c1")),
            ("GET", "/v1/sessions/s1/history", lambda: sdk.get_history("s1")),
            ("GET", "/v1/knowledge-catalog", lambda: sdk.get_knowledge_catalog()),
            ("POST", "/v1/knowledge-selection/preview", lambda: sdk.preview_selection({})),
            ("GET", "/v1/sessions/s1/selection", lambda: sdk.get_session_selection("s1")),
            ("PATCH", "/v1/sessions/s1/selection", lambda: sdk.set_session_selection("s1", {})),
            ("GET", "/v1/sessions/s1/inference", lambda: sdk.get_session_inference("s1")),
            ("PATCH", "/v1/sessions/s1/inference", lambda: sdk.set_session_inference("s1", {})),
            ("GET", "/v1/models/capabilities", lambda: sdk.model_capabilities()),
            ("POST", "/v1/models/discovery", lambda: sdk.discover_runtimes(["t"])),
            ("GET", "/v1/models/runtimes", lambda: sdk.list_runtimes()),
            ("GET", "/v1/models", lambda: sdk.list_models(limit=5)),
            ("GET", "/v1/models/m1", lambda: sdk.get_model("m1")),
            ("GET", "/v1/inference-profiles", lambda: sdk.list_profiles()),
            ("GET", "/v1/inference-profiles/p1", lambda: sdk.get_profile("p1", "r1")),
            ("POST", "/v1/inference-profiles", lambda: sdk.put_profile({})),
            ("PUT", "/v1/inference-profiles/p1", lambda: sdk.put_profile({}, profile_id="p1")),
            ("POST", "/v1/inference-profiles/p1/disable", lambda: sdk.disable_profile("p1", {})),
            ("POST", "/v1/model-installs/preview", lambda: sdk.preview_install({})),
            ("GET", "/v1/jobs/j1", lambda: sdk.get_job("j1")),
            ("POST", "/v1/jobs/j1/cancel", lambda: sdk.cancel_job("j1")),
            ("POST", "/v1/jobs/j1/resume", lambda: sdk.resume_job("j1")),
            ("GET", "/v1/jobs/j1/events", lambda: sdk.job_events("j1", 3)),
            (
                "POST",
                "/v1/answers/a1/feedback",
                lambda: sdk.submit_feedback("a1", {"rating": "like"}),
            ),
            ("GET", "/v1/issues", lambda: sdk.list_issues(limit=2)),
            ("GET", "/v1/issues/i1", lambda: sdk.get_issue("i1")),
            ("PATCH", "/v1/issues/i1", lambda: sdk.resolve_issue("i1", {"status": "resolved"})),
            ("POST", "/v1/issues/i1/retest", lambda: sdk.retest_issue("i1")),
        ]
        for method, path, call in calls:
            result = call()
            request = recorder.requests[-1]
            assert request.method == method, (path, request.method)
            assert request.url.path == path, (path, request.url.path)
            assert request.headers["Authorization"] == "Bearer token-1"
            # ``delete_kb`` returns None by contract; every other call decodes JSON.
            if method == "DELETE" and path == "/v1/kbs/kb1":
                assert result is None
            else:
                assert result is not None, (method, path)

        # Streams: both SSE endpoints are decoded, not treated as JSON.
        answer_events = list(sdk.subscribe_answer("a1", after=4))
        assert answer_events[0].id == 1
        assert recorder.requests[-1].headers["Last-Event-ID"] == "4"
        job_events = list(sdk.subscribe_job("j1"))
        assert job_events[0].event == "answer.completed"

        # Upload puts raw bytes with the right content type and path query.
        sdk.put_upload_file("b1", "dir/a.md", b"payload")
        upload = recorder.requests[-1]
        assert upload.method == "PUT"
        assert upload.url.path == "/v1/uploads/b1/files"
        assert upload.url.params["relative_path"] == "dir/a.md"
        assert upload.content == b"payload"


def test_idempotent_sdk_calls_reject_blank_keys_before_any_request() -> None:
    recorder = Recorder()
    with recorder.client() as sdk:
        for call in (
            lambda: sdk.confirm_install(
                {"preview_id": "p", "preview_hash": "h", "confirmed": True}, " "
            ),
            lambda: sdk.verify_model("m", {"roles": ["generator"]}, "\t"),
            lambda: sdk.resolve_import_conflicts("kb", "p", {}, ""),
        ):
            with pytest.raises(ValueError, match="required"):
                call()
        assert recorder.requests == []


def test_sdk_job_json_replay_and_non_sse_errors() -> None:
    recorder = Recorder()
    with recorder.client() as sdk:
        # A JSON response on a subscribe call is an explicit error, not a silent
        # empty stream. The generator body only runs when consumed.
        events = sdk.subscribe_answer("a1")
        assert recorder.requests == []  # lazy until consumed
        assert events is not None

    def json_only(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[], headers={"content-type": "application/json"})

    with Client("http://127.0.0.1:8000", transport=httpx.MockTransport(json_only)) as sdk:
        with pytest.raises(QAError, match="expected text/event-stream"):
            next(sdk.subscribe_answer("a1"))
        with pytest.raises(QAError, match="expected text/event-stream"):
            next(sdk.subscribe_job("j1"))

    def error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={
            "error": {"code": "CONFLICT", "message": "stale", "details": []},
            "request_id": "req-1",
        })

    with Client("http://127.0.0.1:8000", transport=httpx.MockTransport(error_handler)) as sdk:
        with pytest.raises(QAError) as excinfo:
            list(sdk.subscribe_job("j1"))
    assert excinfo.value.status == 409


def test_sdk_json_error_body_is_not_leaked_as_html() -> None:
    def crash_page(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>bad gateway token=secret</html>")

    with Client("http://127.0.0.1:8000", transport=httpx.MockTransport(crash_page)) as sdk:
        with pytest.raises(QAError) as excinfo:
            sdk.health()
    assert "secret" not in str(excinfo.value)
    assert excinfo.value.code == "INTERNAL_ERROR"


def test_sdk_retest_and_issue_body_are_forwarded_verbatim() -> None:
    recorder = Recorder()
    with recorder.client() as sdk:
        sdk.retest_issue("i1", {"expected_issue_revision": 2})
        assert json.loads(recorder.requests[-1].content) == {"expected_issue_revision": 2}
        sdk.retest_issue("i1")
        assert json.loads(recorder.requests[-1].content) == {}
        sdk.submit_feedback("a1", {"rating": "dislike", "idempotency_key": "k"})
        assert json.loads(recorder.requests[-1].content)["idempotency_key"] == "k"
