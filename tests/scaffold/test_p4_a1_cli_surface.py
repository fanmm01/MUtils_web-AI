"""P4-A1: every CLI command reaches the API with the documented arguments.

The fake client records calls, so the tests assert the CLI contract (paths,
payloads, required flags) without duplicating server-side rules.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

import qa_cli.main as cli

runner = CliRunner()


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []

    def __getattr__(self, name: str):
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return {"ok": True, "call": name}

        return record


@pytest.fixture()
def fake(monkeypatch) -> FakeClient:
    client = FakeClient()
    monkeypatch.setattr(cli, "_client", lambda ctx: client)
    return client


def run(*args: str) -> dict:
    result = runner.invoke(cli.app, ["--json", *args])
    assert result.exit_code == 0, (args, result.output, repr(result.exception))
    return json.loads(result.output)


def test_management_commands_forward_arguments(fake: FakeClient) -> None:
    run("kb", "create", "--name", "产品", "--description", "说明")
    assert fake.calls[-1][0] == "create_kb"
    assert fake.calls[-1][1][0] == {"name": "产品", "description": "说明"}

    run("kb", "list")
    assert fake.calls[-1][0] == "list_kbs"
    run("kb", "get", "kb1")
    assert fake.calls[-1][1] == ("kb1",)
    run("kb", "delete", "kb1", "--expected-etag", "e1")
    assert fake.calls[-1][1] == ("kb1", "e1")
    run("kb", "catalog")
    assert fake.calls[-1][0] == "get_knowledge_catalog"
    run("kb", "versions", "kb1")
    assert fake.calls[-1][0] == "list_versions"
    run("kb", "sources", "kb1")
    assert fake.calls[-1][0] == "list_sources"
    run("kb", "source-roots")
    assert fake.calls[-1][0] == "list_roots"
    run("kb", "scan-root", "r1")
    assert fake.calls[-1][1] == ("r1",)
    run("kb", "publish", "v1", "--expected-active", "v0")
    assert fake.calls[-1][0] == "publish_version"
    assert fake.calls[-1][1] == ("v1", {"expected_active_version_id": "v0"})
    run("kb", "rollback", "kb1", "--target", "v0")
    assert fake.calls[-1][1] == (
        "kb1",
        {"target_version_id": "v0", "expected_active_version_id": None},
    )


def test_content_commands_forward_arguments(fake: FakeClient) -> None:
    run("content", "put-document", "--kb", "kb1", "--title", "t", "--text", "body")
    assert fake.calls[-1][1] == ("kb1", {"kb_id": "kb1", "title": "t", "text": "body"})
    run("content", "put-qa", "--kb", "kb1", "--question", "q", "--answer", "a")
    assert fake.calls[-1][1][1] == {"kb_id": "kb1", "question": "q", "answer": "a"}
    run("content", "import-preview", "--kb", "kb1", "--source", "s1", "--mirror")
    assert fake.calls[-1][1][1]["mode"] == "mirror"
    run(
        "content", "import", "--kb", "kb1", "--source", "s1",
        "--preview-hash", "h1",
    )
    assert fake.calls[-1][1][1]["expected_preview_hash"] == "h1"
    decision = {
        "strategy": "use_source", "source_id": "s1", "relative_path": "a.md",
        "document_id": "doc1", "source_baseline_revision_id": "rev0",
        "manual_revision_id": "rev1", "source_baseline_digest": "d0",
    }
    run(
        "content", "import-resolve", "--kb", "kb1", "--source", "s1",
        "--preview-id", "p1", "--preview-hash", "h1",
        "--decisions-json", json.dumps([decision]),
        "--idempotency-key", "k1",
        "--expected-active-version", "v0",
    )
    name, args, _ = fake.calls[-1]
    assert name == "resolve_import_conflicts"
    assert args[0] == "kb1" and args[1] == "p1" and args[3] == "k1"
    assert args[2]["decisions"][0]["strategy"] == "use_source"
    assert args[2]["expected_active_version_id"] == "v0"


def test_qa_and_session_commands(fake: FakeClient) -> None:
    run("search", "问题", "--auto", "--candidate-kb", "kb1", "--max-kbs", "2", "--top-k", "3")
    name, args, kwargs = fake.calls[-1]
    assert name == "search"
    assert args[0] == "问题"
    assert kwargs["top_k"] == 3
    assert kwargs["selection"]["mode"] == "auto"
    assert kwargs["selection"]["candidate_kb_ids"] == ["kb1"]

    run("history", "s1")
    assert fake.calls[-1][0] == "get_history"
    run("session-selection", "s1")
    assert fake.calls[-1][0] == "get_session_selection"
    run("set-session-selection", "s1", "--kb", "kb1", "--expected-revision", "2")
    assert fake.calls[-1][1][1]["expected_scope_revision"] == 2
    run("session-inference", "s1")
    assert fake.calls[-1][0] == "get_session_inference"
    run(
        "set-session-inference", "s1", "--profile", "p1",
        "--policy", "configured", "--expected-revision", "4",
    )
    assert fake.calls[-1][1][1]["inference"]["policy"] == "configured"
    assert fake.calls[-1][1][1]["expected_inference_revision"] == 4


def test_model_and_job_commands(fake: FakeClient) -> None:
    run("models", "capabilities")
    assert fake.calls[-1][0] == "model_capabilities"
    run("models", "discover", "--target", "t1")
    assert fake.calls[-1][1] == (["t1"],)
    run("models", "runtimes")
    assert fake.calls[-1][0] == "list_runtimes"
    run("models", "list")
    assert fake.calls[-1][0] == "list_models"
    run("models", "profiles")
    assert fake.calls[-1][0] == "list_profiles"
    run("models", "show-profile", "p1")
    assert fake.calls[-1][1] == ("p1",)
    run("models", "put-profile", "--profile", "p1", "--expected-revision", "r1")
    assert fake.calls[-1][1] == ({"expected_revision": "r1"},)
    assert fake.calls[-1][2] == {"profile_id": "p1"}
    run("models", "disable-profile", "p1", "--expected-revision", "r1")
    assert fake.calls[-1][1] == ("p1", {"expected_revision": "r1"})
    run("models", "install-preview", "--target", "t1", "--model", "m1")
    assert fake.calls[-1][1] == ({"target_id": "t1", "model_ref": "m1"},)
    run(
        "models", "install-confirm", "--preview-id", "p1", "--preview-hash", "h1",
        "--idempotency-key", "k1", "--yes",
    )
    assert fake.calls[-1][0] == "confirm_install"
    assert fake.calls[-1][1][0]["confirmed"] is True
    assert fake.calls[-1][2]["idempotency_key"] == "k1"
    run("models", "verify", "m1", "--role", "generator", "--idempotency-key", "k1")
    assert fake.calls[-1][1] == ("m1", {"roles": ["generator"]})
    assert fake.calls[-1][2] == {"idempotency_key": "k1"}

    run("jobs", "get", "j1")
    assert fake.calls[-1][0] == "get_job"
    run("jobs", "cancel", "j1")
    assert fake.calls[-1][0] == "cancel_job"
    run("jobs", "resume", "j1")
    assert fake.calls[-1][0] == "resume_job"


def test_feedback_commands(fake: FakeClient) -> None:
    run("feedback", "submit", "a1", "--rating", "dislike", "--comment", "c")
    assert fake.calls[-1][1] == ("a1", {"rating": "dislike", "comment": "c"})
    run("feedback", "submit", "a1", "--rating", "like", "--idempotency-key", "k1")
    assert fake.calls[-1][1][1]["idempotency_key"] == "k1"
    run("feedback", "issues", "--limit", "3", "--cursor", "i0", "--status", "open")
    assert fake.calls[-1][2] == {"limit": 3, "cursor": "i0", "status": "open"}
    run("feedback", "issue", "i1")
    assert fake.calls[-1][1] == ("i1",)
    run(
        "feedback", "resolve", "i1", "--note", "n", "--expected-revision", "2",
        "--linked-version-id", "v1", "--linked-revision-id", "r1",
    )
    assert fake.calls[-1][1][1] == {
        "status": "resolved", "note": "n", "expected_revision": 2,
        "linked_version_id": "v1", "linked_revision_id": "r1",
    }
    run("feedback", "retest", "i1", "--profile-id", "p1", "--expected-revision", "2")
    assert fake.calls[-1][1][1] == {
        "inference": {"profile_id": "p1", "policy": "local_only"},
        "expected_issue_revision": 2,
    }


def test_cli_human_output_and_plain_ack(fake: FakeClient, monkeypatch) -> None:
    result = runner.invoke(cli.app, ["kb", "get", "kb1"])
    assert result.exit_code == 0
    assert '"ok": true' in result.output

    class NoneClient(FakeClient):
        def delete_kb(self, *args, **kwargs):
            self.calls.append(("delete_kb", args, kwargs))
            return None

    monkeypatch.setattr(cli, "_client", lambda ctx: NoneClient())
    result = runner.invoke(cli.app, ["kb", "delete", "kb1"])
    assert result.exit_code == 0
    assert result.output.strip() == "ok"


def test_jobs_events_prints_one_json_per_line(fake: FakeClient, monkeypatch) -> None:
    class StreamClient(FakeClient):
        def job_events(self, job_id, last_id=None):
            return iter([{"id": 1}, {"id": 2}])

    monkeypatch.setattr(cli, "_client", lambda ctx: StreamClient())
    result = runner.invoke(cli.app, ["jobs", "events", "j1"])
    assert result.exit_code == 0
    assert [json.loads(line) for line in result.output.strip().splitlines()] == [
        {"id": 1}, {"id": 2}
    ]


def test_json_error_exit_and_unknown_error_code(monkeypatch, capsys) -> None:
    from qa_client import QAError

    class FailingClient(FakeClient):
        def search(self, *args, **kwargs):
            raise QAError("INTERNAL_ERROR", "boom", status=500, request_id="req-x")

    monkeypatch.setattr(cli, "_client", lambda ctx: FailingClient())
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--json", "search", "q"])
    assert excinfo.value.code == 1
    payload = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert payload["code"] == "INTERNAL_ERROR"
    assert payload["request_id"] == "req-x"
