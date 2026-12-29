"""Wave 2 Worker D regression tests for Clients/python and Clients/cli.

Covers 1-to-1 regressions for:
- B-P0-05: CLI ``--source-output`` path traversal / unsafe filename sanitization
- B-P0-09: Python SDK path-segment encoding, dot-segment rejection, query encoding
- B-P1-44: Python SDK ``Client.readiness()`` accepting 503 Readiness JSON
- B-P1-45: CLI ``qa ask --session`` preserving session inference when flags omitted
- B-P2-27: Python SSE EOF truncation safety, ``list_issues_page``, 7 management
  methods, optional args, and CLI ``qa models put-profile`` options
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

import qa_cli.main as cli
from qa_client import Client, QAError
from qa_client.files import upload_directory
from qa_client.sse import decode_sse

runner = CliRunner()


def _mock_client(handler) -> Client:
    return Client("http://127.0.0.1:8000", transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# B-P0-05: CLI --source-output path traversal & filename sanitization
# ---------------------------------------------------------------------------


def _citation_answer(revision_id: Any, citation_id: str = "cit_1") -> dict[str, Any]:
    citation = {
        "citation_id": citation_id,
        "chunk_id": "chunk_1",
        "quote": "原文片段",
        "kb_id": "kb1",
        "version_id": "v1",
        "revision_id": revision_id,
        "locator": {"kind": "markdown_lines", "start_line": 1, "end_line": 1},
        "content_hash": "hash",
        "revision_digest": "sha256:" + "a" * 64,
    }
    return {
        "answer": {
            "answer_id": "a1",
            "session_id": "s1",
            "question": "q",
            "status": "completed",
            "text": "答复",
            "answer_mode": "organized",
            "answer_points": [],
            "source_evidence": [
                {
                    "evidence_id": "ev_1",
                    "ref": 1,
                    "kb_name": "KB",
                    "document_title": "Doc",
                    "selected": True,
                    "citation": citation,
                }
            ],
            "citations": [citation],
        },
        "handle": None,
    }


class _FullSourceClient:
    def __init__(self, payload: dict[str, Any], markdown: str = "# Safe body\n") -> None:
        self.payload = payload
        self.markdown = markdown

    def ask(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.payload

    def get_citation(self, answer_id: str, citation_id: str) -> dict[str, Any]:
        return {
            "context": None,
            "document_path": f"/v1/answers/{answer_id}/citations/{citation_id}/document",
            "document_markdown_path": (
                f"/v1/answers/{answer_id}/citations/{citation_id}/document?format=markdown"
            ),
        }

    def get_citation_markdown(self, answer_id: str, citation_id: str) -> str:
        return self.markdown

    def citation_document_url(
        self, answer_id: str, citation_id: str, *, markdown: bool = False
    ) -> str:
        base = f"http://127.0.0.1:8000/v1/answers/{answer_id}/citations/{citation_id}/document"
        return base + ("?format=markdown" if markdown else "")


@pytest.mark.parametrize(
    ("revision_id", "citation_id", "forbidden_parent_name"),
    [
        ("../escaped", "cit_1", "escaped.md"),
        ("../../escaped", "cit_1", "escaped.md"),
        (r"..\win_escaped", "cit_1", "win_escaped.md"),
        ("C:drive_escaped", "cit_1", "drive_escaped.md"),
        (r"C:\Windows\evil", "cit_1", "evil.md"),
        ("CON", "cit_1", None),
        ("..", "cit_safe", None),
        (".", "cit_safe", None),
        ("", "cit_safe", None),
        ("///", "cit_safe", None),
        ("..", "..", None),
    ],
)
def test_b_p0_05_source_output_blocks_path_traversal_and_sanitizes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    revision_id: str,
    citation_id: str,
    forbidden_parent_name: str | None,
) -> None:
    out_dir = tmp_path / "exports"
    client = _FullSourceClient(_citation_answer(revision_id, citation_id=citation_id))
    monkeypatch.setattr(cli, "_client", lambda ctx: client)

    result = runner.invoke(
        cli.app,
        ["ask", "q", "--full-source", "--source-output", str(out_dir)],
    )
    assert result.exit_code == 0, result.output

    if forbidden_parent_name is not None:
        assert not (tmp_path / forbidden_parent_name).exists()

    written = list(out_dir.iterdir())
    assert len(written) == 1
    assert written[0].resolve().parent == out_dir.resolve()
    assert written[0].suffix == ".md"
    assert written[0].read_text(encoding="utf-8") == client.markdown

    if revision_id in {"..", ".", "", "///"} and citation_id == "cit_safe":
        assert written[0].name == "cit_safe.md"
    if revision_id == ".." and citation_id == "..":
        assert written[0].name == "citation.md"


def test_b_p0_05_source_output_refuses_resolved_escape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out_dir = tmp_path / "exports"
    out_dir.mkdir()
    outside_target = tmp_path / "outside.md"
    expected_child = out_dir.resolve() / "rev_1.md"

    original_resolve = Path.resolve

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        if self == expected_child:
            return outside_target
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    client = _FullSourceClient(_citation_answer("rev_1"))

    with pytest.raises(ValueError, match="outside source_output"):
        cli._echo_citation_reading(
            client,  # type: ignore[arg-type]
            "a1",
            client.payload["answer"]["citations"][0],
            full_source=True,
            source_output=str(out_dir),
        )
    assert not outside_target.exists()


# ---------------------------------------------------------------------------
# B-P0-09: Python SDK path-segment encoding, dot-segment rejection, query encoding
# ---------------------------------------------------------------------------


def test_b_p0_09_sdk_encodes_path_segments_and_blocks_dot_segments() -> None:
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path)
        return httpx.Response(200, json={})

    with _mock_client(handler) as client:
        client.get_kb("../capabilities")
        client.get_model("local:hf.co/Qwen/Qwen2.5:latest")
        client.get_citation("ans/1", "cit?x=1#frag")
        client.resolve_import_conflicts("kb/1", "prev/2", {}, "idem-1")

        for bad in ("", ".", ".."):
            with pytest.raises(ValueError):
                client.get_kb(bad)
            with pytest.raises(ValueError):
                client.get_document(bad)
            with pytest.raises(ValueError):
                client.document_reading_url(bad, "rev1")
            with pytest.raises(ValueError):
                client.citation_document_url(bad, "cit1")
            with pytest.raises(ValueError):
                client.citation_document_url("ans1", bad)
            with pytest.raises(ValueError):
                list(client.subscribe_answer(bad))
            with pytest.raises(ValueError):
                list(client.subscribe_job(bad))

    assert seen == [
        b"/v1/kbs/..%2Fcapabilities",
        b"/v1/models/local%3Ahf.co%2FQwen%2FQwen2.5%3Alatest",
        b"/v1/answers/ans%2F1/citations/cit%3Fx%3D1%23frag",
        b"/v1/kbs/kb%2F1/imports/prev%2F2/resolve",
    ]


def test_b_p0_09_url_builders_encode_segments_and_queries() -> None:
    with _mock_client(lambda req: httpx.Response(200, json={})) as client:
        assert (
            client.document_reading_url("doc/1", "rev1&format=markdown")
            == "http://127.0.0.1:8000/v1/documents/doc%2F1/read?revision_id=rev1%26format%3Dmarkdown"
        )
        assert (
            client.citation_document_url("ans/1", "cit/2", markdown=True)
            == "http://127.0.0.1:8000/v1/answers/ans%2F1/citations/cit%2F2/document?format=markdown"
        )
        assert (
            client.citation_document_url("ans/1", "cit/2", markdown=False)
            == "http://127.0.0.1:8000/v1/answers/ans%2F1/citations/cit%2F2/document"
        )


def test_b_p0_09_upload_directory_encodes_and_validates_segments(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.md").write_text("hello", encoding="utf-8")

    seen: list[tuple[str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.raw_path))
        if request.url.path == "/v1/uploads":
            return httpx.Response(202, json={"batch_id": "../batch"})
        if request.url.raw_path.endswith(b"/complete"):
            return httpx.Response(200, json={"complete": True})
        if request.url.raw_path.endswith(b"/preview"):
            return httpx.Response(202, json={"preview_hash": "h1"})
        if request.url.raw_path.endswith(b"/imports"):
            return httpx.Response(202, json={"job_id": "j1"})
        return httpx.Response(202)

    with _mock_client(handler) as client:
        with pytest.raises(ValueError, match="kb_id"):
            upload_directory(client, root, source_id="src1", kb_id="..")
        assert seen == []

        result = upload_directory(client, root, source_id="src1", kb_id="../kb")
        assert result["job_id"] == "j1"

    assert seen == [
        ("POST", b"/v1/uploads"),
        ("PUT", b"/v1/uploads/..%2Fbatch/files?relative_path=a.md"),
        ("POST", b"/v1/uploads/..%2Fbatch/complete"),
        ("POST", b"/v1/kbs/..%2Fkb/imports/preview"),
        ("POST", b"/v1/kbs/..%2Fkb/imports"),
    ]

    # Server returning dot-segment batch_id is rejected before PUT/complete.
    bad_calls: list[bytes] = []

    def bad_batch_handler(request: httpx.Request) -> httpx.Response:
        bad_calls.append(request.url.raw_path)
        return httpx.Response(202, json={"batch_id": ".."})

    with _mock_client(bad_batch_handler) as client:
        with pytest.raises(ValueError, match="batch_id"):
            upload_directory(client, root, source_id="src1")
    assert bad_calls == [b"/v1/uploads"]


# ---------------------------------------------------------------------------
# B-P1-44: Client.readiness() returns parsed JSON on 503
# ---------------------------------------------------------------------------


def test_b_p1_44_readiness_accepts_503_body_and_still_raises_500() -> None:
    not_ready = {
        "ready": False,
        "reason": "management/retrieval/answer readiness is not fully verified",
        "mode": "operational",
        "management_api_ready": True,
        "retrieval_roles_ready": True,
        "answer_roles_ready": False,
    }
    ready = {**not_ready, "ready": True, "answer_roles_ready": True}
    statuses = [
        httpx.Response(503, json=not_ready),
        httpx.Response(200, json=ready),
        httpx.Response(
            500,
            json={
                "error": {"code": "INTERNAL_ERROR", "message": "boom", "details": []},
                "request_id": "req-500",
            },
        ),
    ]

    with _mock_client(lambda req: statuses.pop(0)) as client:
        assert client.readiness() == not_ready
        assert client.readiness() == ready
        with pytest.raises(QAError) as exc_info:
            client.readiness()
    assert exc_info.value.status == 500
    assert exc_info.value.code == "INTERNAL_ERROR"


# ---------------------------------------------------------------------------
# B-P1-45: qa ask --session preserves session inference when flags are omitted
# ---------------------------------------------------------------------------


def test_b_p1_45_cli_ask_omits_inference_by_default_and_sets_when_specified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"answer": None, "handle": None})

    transport = httpx.MockTransport(handler)
    real_client = cli.Client
    monkeypatch.setattr(
        cli,
        "Client",
        lambda base_url, credential=None, timeout=30.0: real_client(
            base_url, credential, timeout, transport=transport
        ),
    )

    # Neither --inference-profile nor --inference-policy -> inference is None.
    r1 = runner.invoke(cli.app, ["--json", "ask", "问题", "--session", "sess-1"])
    assert r1.exit_code == 0, r1.output
    assert bodies[-1]["session_id"] == "sess-1"
    assert bodies[-1]["inference"] is None

    # Only --inference-profile -> defaults policy to local_only.
    r2 = runner.invoke(
        cli.app,
        ["--json", "ask", "问题", "--session", "sess-1", "--inference-profile", "prof-1"],
    )
    assert r2.exit_code == 0, r2.output
    assert bodies[-1]["inference"] == {"profile_id": "prof-1", "policy": "local_only"}

    # Only --inference-policy -> profile_id None, explicit policy.
    r3 = runner.invoke(
        cli.app,
        ["--json", "ask", "问题", "--session", "sess-1", "--inference-policy", "configured"],
    )
    assert r3.exit_code == 0, r3.output
    assert bodies[-1]["inference"] == {"profile_id": None, "policy": "configured"}

    # Both flags -> both forwarded.
    r4 = runner.invoke(
        cli.app,
        [
            "--json",
            "ask",
            "问题",
            "--inference-profile",
            "prof-2",
            "--inference-policy",
            "configured",
        ],
    )
    assert r4.exit_code == 0, r4.output
    assert bodies[-1]["inference"] == {"profile_id": "prof-2", "policy": "configured"}


# ---------------------------------------------------------------------------
# B-P2-27: SSE EOF truncation, list_issues_page, 7 methods, optional args, CLI put-profile
# ---------------------------------------------------------------------------


def test_b_p2_27_sse_discards_truncated_unterminated_eof_buffers() -> None:
    # Complete event followed by truncated JSON on EOF: only complete event yielded.
    stream = (
        b'id: 1\nevent: answer.delta\ndata: {"text":"ok"}\n\n'
        b'id: 2\nevent: answer.delta\ndata: {"text":"truncated'
    )
    events = list(decode_sse([stream]))
    assert len(events) == 1
    assert events[0].id == 1
    assert events[0].json() == {"text": "ok"}

    # Truncated single JSON payload.
    assert list(decode_sse([b'id: 1\nevent: answer.delta\ndata: {"text":"cut'])) == []
    # Header-only EOF without data.
    assert list(decode_sse([b"id: 1\nevent: answer.delta\n"])) == []
    # Truncated UTF-8 sequence at EOF must not raise UnicodeDecodeError.
    assert list(decode_sse([b'id: 1\nevent: answer.delta\ndata: {"text":"\xe4'])) == []
    # Valid data followed by unterminated trailing header field.
    assert list(decode_sse([b'data: {"ok":true}\nevent: trun'])) == []
    # Truncated non-object scalar without blank-line terminator.
    assert list(decode_sse([b"event: answer.delta\ndata: 12"])) == []


def test_b_p2_27_list_issues_page_parses_headers_and_preserves_list_issues() -> None:
    stats_payload = {"total": 7, "sources": {"user_dislike": 5}, "refusal_reasons": {}}
    responses = [
        httpx.Response(
            200,
            json=[{"issue_id": "i1"}, {"issue_id": "i2"}],
            headers={
                "X-Next-Cursor": "cur-2",
                "X-Issue-Stats": json.dumps(stats_payload),
            },
        ),
        httpx.Response(200, json=[{"issue_id": "i3"}], headers={"X-Issue-Stats": "not-json"}),
        httpx.Response(200, json=[{"issue_id": "i1"}]),
    ]
    seen_queries: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_queries.append(dict(request.url.params))
        return responses.pop(0)

    with _mock_client(handler) as client:
        page1 = client.list_issues_page(limit=2, include_stats=True)
        assert page1 == {
            "items": [{"issue_id": "i1"}, {"issue_id": "i2"}],
            "next_cursor": "cur-2",
            "stats": stats_payload,
        }
        page2 = client.list_issues_page(limit=2, cursor="cur-2")
        assert page2 == {"items": [{"issue_id": "i3"}], "next_cursor": None, "stats": None}
        # Existing list_issues remains a bare list.
        bare = client.list_issues(limit=1)
        assert bare == [{"issue_id": "i1"}]

    assert seen_queries[0] == {"limit": "2", "include_stats": "true"}
    assert seen_queries[1] == {"limit": "2", "cursor": "cur-2"}


def test_b_p2_27_optional_params_and_seven_management_methods() -> None:
    recorded: list[tuple[str, bytes, dict[str, str], dict[str, str], Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded.append(
            (
                request.method,
                request.url.raw_path,
                dict(request.url.params),
                dict(request.headers),
                body,
            )
        )
        if request.method == "DELETE" and request.url.path.startswith("/v1/sources/"):
            return httpx.Response(204)
        return httpx.Response(200, json={"ok": True})

    with _mock_client(handler) as client:
        client.update_kb("kb/1", {"name": "New"}, expected_etag="etag-9")
        client.retest_issue("iss/1", {"expected_issue_revision": 2}, idempotency_key="retest-k1")
        client.sync_source("src/1", {"relative_paths": ["a.md"]}, mode="mirror", stage=True)
        client.publish_kb("kb/1", {"expected_active_version_id": "v1"})
        client.get_qa("qa/1")
        client.update_qa("qa/1", {"kb_id": "kb1", "question": "q", "answer": "a"})
        client.delete_qa("qa/1", expected_revision_id="rev-7")
        client.update_source("src/1", {"source_id": "src/1", "kb_id": "kb1"})
        assert client.delete_source("src/1") is None
        client.list_document_chunks("doc/1", "rev-2", limit=25, cursor=50)

    assert recorded[0][:3] == (
        "PATCH",
        b"/v1/kbs/kb%2F1?expected_etag=etag-9",
        {"expected_etag": "etag-9"},
    )
    assert recorded[1][0] == "POST"
    assert recorded[1][1] == b"/v1/issues/iss%2F1/retest"
    assert recorded[1][3]["idempotency-key"] == "retest-k1"
    assert recorded[1][4] == {"expected_issue_revision": 2}

    assert recorded[2][0] == "POST"
    assert recorded[2][1].startswith(b"/v1/sources/src%2F1/sync?")
    assert recorded[2][2] == {"mode": "mirror", "stage": "true"}
    assert recorded[2][4] == {"relative_paths": ["a.md"]}

    assert recorded[3][0:2] == ("POST", b"/v1/kbs/kb%2F1/publish")
    assert recorded[3][4] == {"expected_active_version_id": "v1"}

    assert recorded[4][0:2] == ("GET", b"/v1/qa-pairs/qa%2F1")
    assert recorded[5][0:2] == ("PATCH", b"/v1/qa-pairs/qa%2F1")
    assert recorded[6][:3] == (
        "DELETE",
        b"/v1/qa-pairs/qa%2F1?expected_revision_id=rev-7",
        {"expected_revision_id": "rev-7"},
    )
    assert recorded[7][0:2] == ("PATCH", b"/v1/sources/src%2F1")
    assert recorded[8][0:2] == ("DELETE", b"/v1/sources/src%2F1")
    assert recorded[9][0] == "GET"
    assert recorded[9][1].startswith(b"/v1/documents/doc%2F1/chunks?")
    assert recorded[9][2] == {"revision_id": "rev-2", "limit": "25", "cursor": "50"}


def test_b_p2_27_cli_put_profile_supports_roles_policy_and_rewriter_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[dict[str, Any], str | None]] = []

    class FakeClient:
        def put_profile(
            self, body: dict[str, Any], profile_id: str | None = None
        ) -> dict[str, Any]:
            calls.append((body, profile_id))
            return {"profile_id": profile_id or "new", **body}

    monkeypatch.setattr(cli, "_client", lambda ctx: FakeClient())

    # Backwards-compatible invocation keeps exact minimal payload.
    r_min = runner.invoke(
        cli.app,
        ["--json", "models", "put-profile", "--profile", "p1", "--expected-revision", "r1"],
    )
    assert r_min.exit_code == 0, r_min.output
    assert calls[-1] == ({"expected_revision": "r1"}, "p1")

    roles = {
        "generator": {
            "model_id": "ollama:qwen3:8b",
            "exact_tag": "qwen3:8b",
            "identity_status": "unresolved",
        }
    }
    r_full = runner.invoke(
        cli.app,
        [
            "--json",
            "models",
            "put-profile",
            "--profile",
            "p2",
            "--expected-revision",
            "r2",
            "--roles-json",
            json.dumps(roles),
            "--policy",
            "configured",
            "--rewriter-enabled",
        ],
    )
    assert r_full.exit_code == 0, r_full.output
    assert calls[-1] == (
        {
            "expected_revision": "r2",
            "roles": roles,
            "policy_default": "configured",
            "rewriter_enabled": True,
        },
        "p2",
    )

    r_no_rewriter = runner.invoke(
        cli.app,
        ["--json", "models", "put-profile", "--no-rewriter-enabled"],
    )
    assert r_no_rewriter.exit_code == 0, r_no_rewriter.output
    assert calls[-1] == ({"expected_revision": None, "rewriter_enabled": False}, None)

    # Invalid JSON / non-object JSON rejected cleanly.
    r_bad_json = runner.invoke(
        cli.app, ["models", "put-profile", "--roles-json", "{invalid"]
    )
    assert r_bad_json.exit_code != 0
    assert "valid JSON" in r_bad_json.output

    r_bad_type = runner.invoke(
        cli.app, ["models", "put-profile", "--roles-json", "[]"]
    )
    assert r_bad_type.exit_code != 0
    assert "JSON object" in r_bad_type.output
