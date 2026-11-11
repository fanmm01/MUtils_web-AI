"""Local traces are opt-in, bounded, redacted and never block answer execution."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from qa_infrastructure.sqlite import SQLiteStore
from qa_infrastructure.tracing import AnswerTraceRecorder
from qa_service.settings import Settings, load_settings


def test_organized_and_trace_settings_defaults_are_read_only(tmp_path: Path) -> None:
    settings = load_settings({"QA_DATA_DIR": str(tmp_path / "unused")})
    assert settings.organized_answers is True
    assert settings.retrieval_fetch_k == 30
    assert settings.candidate_pool_k == 10
    assert settings.answer_max_points == 8
    assert settings.generation_context_tokens == 8192
    assert settings.max_model_output_chars == 64000
    assert settings.debug_trace == "off"
    assert settings.trace_launch_id == ""
    assert settings.trace_max_bytes == 2 * 1024 * 1024
    assert settings.trace_retention_days == 7
    assert not settings.vector.configured
    assert not settings.data_dir.exists()


def test_settings_load_explicit_organized_and_trace_environment() -> None:
    settings = load_settings({
        "QA_ORGANIZED_ANSWERS": "false", "QA_RETRIEVAL_FETCH_K": "42",
        "QA_CANDIDATE_POOL_K": "9", "QA_ANSWER_MAX_POINTS": "6",
        "QA_GENERATION_CONTEXT_TOKENS": "12288", "QA_MAX_MODEL_OUTPUT_CHARS": "32000",
        "QA_DEBUG_TRACE": "local", "QA_TRACE_LAUNCH_ID": "launch1",
        "QA_TRACE_MAX_BYTES": "2048", "QA_TRACE_RETENTION_DAYS": "2",
        "QA_VECTOR_DIMENSION": "384", "QA_VECTOR_NORMALIZED": "false",
        "QA_VECTOR_PREPROCESSING": "passage", "QA_VECTOR_TRUNCATION_POLICY": "truncate",
        "QA_VECTOR_TRUNCATION_TOKENS": "512", "QA_VECTOR_PROFILE_KEY": "explicit",
    })
    assert settings.organized_answers is False
    assert (settings.retrieval_fetch_k, settings.candidate_pool_k, settings.answer_max_points) == (
        42, 9, 6,
    )
    assert settings.generation_context_tokens == 12288
    assert settings.max_model_output_chars == 32000
    assert settings.debug_trace == "local"
    assert settings.trace_launch_id == "launch1"
    assert settings.trace_max_bytes == 2048
    assert settings.trace_retention_days == 2
    assert settings.vector.model_dump() == {
        "dimension": 384, "normalized": False, "preprocessing": "passage",
        "truncation_tokens": 512, "truncation_policy": "truncate", "profile_key": "explicit",
    }


@pytest.mark.parametrize("value", ["FALSE", "0", "off", "no"])
def test_settings_explicit_false_variants(value: str) -> None:
    assert load_settings({"QA_ORGANIZED_ANSWERS": value}).organized_answers is False


@pytest.mark.parametrize("env", [
    {"QA_DEBUG_TRACE": "yes"}, {"QA_RETRIEVAL_FETCH_K": "0"},
    {"QA_CANDIDATE_POOL_K": "-1"}, {"QA_ANSWER_MAX_POINTS": "0"},
    {"QA_GENERATION_CONTEXT_TOKENS": "0"}, {"QA_MAX_MODEL_OUTPUT_CHARS": "-1"},
    {"QA_TRACE_MAX_BYTES": "0"}, {"QA_TRACE_RETENTION_DAYS": "0"},
    {"QA_ORGANIZED_ANSWERS": "perhaps"},
])
def test_settings_reject_invalid_configuration(env: dict[str, str]) -> None:
    with pytest.raises((ValueError, ValidationError)):
        load_settings(env)


async def test_off_mode_persists_only_safe_metadata_and_never_creates_trace_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    store = SQLiteStore(tmp_path / "qa.sqlite3")
    result = await store.migrate()
    assert result.version >= 17
    assert "017_answer_traces.sql" in result.applied
    await store.open()
    try:
        recorder = AnswerTraceRecorder(tmp_path, launch_id="launch", store=store)
        assert recorder.trace_id("ans1") == "ans1"
        with caplog.at_level(logging.INFO, logger="qa_infrastructure.tracing"):
            await recorder.record(
                answer_id="ans1", stage="prompt.built", call_id="call1", attempt=1,
                outcome="ok", message="private_question",
                details={"excerpt": "private excerpt", "count": 4, "nested": {"text": "private"}},
                payload={"question": "private question", "prompt": "private prompt"},
            )
        row = await store.fetchone("SELECT * FROM answer_traces WHERE answer_id = ?", ("ans1",))
        assert row is not None
        assert row["trace_id"] == "ans1"
        assert row["stage"] == "prompt.built"
        assert row["call_id"] == "call1"
        assert row["attempt"] == 1
        assert row["payload_path"] is None
        assert row["payload_bytes"] == 0
        assert row["mode"] == "off"
        assert row["reason_code"] == "stage_completed"
        assert row["message"] == "本轮阶段执行完成。"
        details = json.loads(row["details_json"])
        assert details["message_chars"] == 16
        assert len(details["message_digest"]) == 64
        assert details["count"] == 4
        assert "excerpt" not in details
        assert len(details["sha256"]) == 64
        rendered = json.dumps(dict(row)) + caplog.text
        for text in ("private_question", "private excerpt", "private question", "private prompt"):
            assert text not in rendered
        assert "prompt.built" in caplog.text
        assert not (tmp_path / "logs").exists()
    finally:
        await store.close()


@pytest.mark.parametrize(("stage", "outcome", "message", "details", "expected_code"), [
    ("prompt.budget", "limited", "private context", {}, "context_budget_exceeded"),
    ("terminal", "failed", "private failure", {"reason_code": "PROVIDER_UNAVAILABLE"},
     "provider_unavailable"),
    ("model.call.finished", "failed", "private failure", {"reason_code": "OutputLimitExceeded"},
     "model_output_limit"),
    ("repair.exhausted", "fallback", "private content", {}, "selector_fallback"),
    ("repair.exhausted", "limited", "选择纠错提示词超出预算，不增加额外调用。", {},
     "repair_context_budget_exceeded"),
    ("terminal", "source_only", "private coverage note", {}, "answer_source_only"),
    ("unknown.stage", "failed", "private content", {"message_code": "numeric_mismatch"},
     "numeric_mismatch"),
    ("unknown.stage", "ok", "private content", {"reason_code": "private_reason_code"},
     "stage_completed"),
])
async def test_fixed_reason_templates_are_readable_without_retaining_free_form_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, stage: str, outcome: str,
    message: str, details: dict, expected_code: str,
) -> None:
    from qa_infrastructure.tracing import REASON_MESSAGES

    store = SQLiteStore(tmp_path / "qa.sqlite3")
    await store.migrate()
    await store.open()
    try:
        recorder = AnswerTraceRecorder(tmp_path, store=store)
        with caplog.at_level(logging.INFO, logger="qa_infrastructure.tracing"):
            await recorder.record(
                answer_id="ans1", stage=stage, outcome=outcome, message=message, details=details,
            )
        row = await store.fetchone("SELECT * FROM answer_traces")
        assert row is not None
        assert row["reason_code"] == expected_code
        assert row["message"] == REASON_MESSAGES[expected_code]
        assert expected_code in caplog.text
        assert REASON_MESSAGES[expected_code] in caplog.text
        rendered = caplog.text + json.dumps(dict(row), ensure_ascii=False)
        assert "private" not in rendered
        assert "reason_code" not in json.loads(row["details_json"])
        assert not (tmp_path / "logs").exists()
    finally:
        await store.close()


async def test_local_payload_recursively_redacts_credentials_and_omits_hidden_reasoning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("QA_EXTERNAL_MODEL_API_KEY", "sk-test-distinct-secret")
    monkeypatch.setenv("SERVICE_PASSWORD", "specific-pass-123")
    monkeypatch.setenv("PIN_SECRET", "83490721")
    recorder = AnswerTraceRecorder(tmp_path, mode="local", launch_id="launch")
    payload = {
        "question": "private Chinese question 中文", "prompt": "token sk-test-distinct-secret",
        "header_text": "Authorization: Bearer unlisted-bearer api_key=unlisted-key",
        "authenticated_url": "https://unlisted-user:unlisted-pass@host.test/path",
        "output": "<think>hidden scratchpad</think>public answer",
        "nested": [{"Authorization": "Bearer other-private-value", "api-key": "other-key"}],
        "cookie": "session=secret", "details": {"password": "arbitrary-pass"},
        "url": "https://host.test/?secret=specific-pass-123", "numeric": 83490721,
        "reasoning_content": "provider hidden reasoning",
        "chain_of_thought": "do not retain chain",
        "blocks": [
            {"type": "reasoning", "text": "private reasoning block"},
            {"channel": "analysis", "content": "private analysis block"},
            {"type": "output_text", "text": "public block"},
        ],
    }
    with caplog.at_level(logging.INFO, logger="qa_infrastructure.tracing"):
        await recorder.record(
            answer_id="ans1", stage="model.call", message="private readable diagnostic",
            details={"text": "private detailed excerpt", "authorization": "secret auth"},
            payload=payload,
        )
    files = list((tmp_path / "logs" / "traces" / "launch" / "ans1").glob("*.json"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    saved = json.loads(text)
    assert saved["payload"]["question"] == "private Chinese question 中文"
    assert saved["payload"]["output"] == "[OMITTED_REASONING]public answer"
    assert saved["payload"]["nested"][0]["Authorization"] == "[REDACTED]"
    assert saved["payload"]["numeric"] == "[REDACTED]"
    assert saved["payload"]["blocks"] == [
        "[OMITTED_REASONING]", "[OMITTED_REASONING]",
        {"type": "output_text", "text": "public block"},
    ]
    assert saved["payload"]["header_text"] == (
        "Authorization: Bearer [REDACTED] api_key=[REDACTED]"
    )
    assert saved["payload"]["authenticated_url"] == "https://[REDACTED]@host.test/path"
    assert saved["message"] == "private readable diagnostic"
    assert saved["details"]["text"] == "private detailed excerpt"
    for secret in (
        "sk-test-distinct-secret", "specific-pass-123", "83490721", "other-private-value",
        "other-key", "arbitrary-pass", "session=secret", "secret auth", "hidden scratchpad",
        "provider hidden reasoning", "do not retain chain", "private reasoning block",
        "private analysis block", "unlisted-bearer", "unlisted-key", "unlisted-user",
        "unlisted-pass",
    ):
        assert secret not in text
        assert secret not in caplog.text
    assert "private Chinese question" not in caplog.text
    assert "private readable diagnostic" not in caplog.text
    assert "private detailed excerpt" not in caplog.text
    assert payload["nested"][0]["Authorization"] == "Bearer other-private-value"


async def test_local_payload_index_tracks_exact_saved_file(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "qa.sqlite3")
    await store.migrate()
    await store.open()
    try:
        recorder = AnswerTraceRecorder(tmp_path, "local", "launch", store=store)
        await recorder.record(
            answer_id="ans1", stage="model.call", call_id="call1", attempt=2,
            payload={"output": "answer text"},
        )
        row = await store.fetchone("SELECT * FROM answer_traces")
        assert row is not None
        assert row["payload_path"].startswith("logs/traces/launch/ans1/")
        path = tmp_path / row["payload_path"]
        saved = json.loads(path.read_bytes())
        assert saved["metadata"]["record_id"] == row["record_id"]
        assert saved["metadata"]["call_id"] == "call1"
        assert row["payload_bytes"] == path.stat().st_size
        serialized = json.dumps(
            {"output": "answer text"}, sort_keys=True, separators=(",", ":")
        ).encode()
        assert row["payload_digest"] == hashlib.sha256(serialized).hexdigest()
        assert row["mode"] == "local"
        assert "answer text" not in json.dumps(dict(row))
    finally:
        await store.close()


async def test_payload_byte_limit_includes_utf8_and_truncation_metadata(tmp_path: Path) -> None:
    recorder = AnswerTraceRecorder(tmp_path, "local", "launch", max_bytes=512)
    await recorder.record(
        answer_id="ans1", stage="model.call",
        payload={"output": "中文模型原始输出\\\"\n" * 1000},
    )
    path, = recorder.trace_dir.rglob("*.json")
    data = path.read_bytes()
    assert len(data) <= 512
    document = json.loads(data)
    assert document["truncated"] is True
    assert document["original_bytes"] > 512
    assert len(document["sha256"]) == 64
    assert document["preview"]


async def test_tiny_byte_limit_skips_payload_but_retains_truncation_index(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "qa.sqlite3")
    await store.migrate()
    await store.open()
    try:
        recorder = AnswerTraceRecorder(tmp_path, "local", "launch", max_bytes=1, store=store)
        await recorder.record(answer_id="ans1", stage="model.call", payload={"text": "x"})
        row = await store.fetchone("SELECT * FROM answer_traces")
        assert row is not None
        assert row["truncated"] == 1
        assert row["payload_bytes"] == 0
        assert row["payload_path"] is None
        assert not (tmp_path / "logs").exists()
    finally:
        await store.close()


async def test_untrusted_ids_cannot_escape_trace_directory(tmp_path: Path) -> None:
    recorder = AnswerTraceRecorder(tmp_path, "local", "../../outside-launch")
    for value in ("../../outside-answer", "C:\\outside", "/absolute", "..", "CON", "tail."):
        assert recorder.trace_id(value) == value
        await recorder.record(
            answer_id=value, stage="../../stage", call_id="../../call", payload={"text": "safe"},
        )
    files = list((tmp_path / "logs" / "traces").rglob("*.json"))
    assert len(files) == 6
    for path in files:
        assert path.resolve().is_relative_to((tmp_path / "logs" / "traces").resolve())
        assert path.parent.name.startswith("id_")
        saved = json.loads(path.read_bytes())
        assert saved["metadata"]["stage"].startswith("id_")
        assert saved["metadata"]["call_id"] == "../../call"
        assert saved["metadata"]["trace_id"] == saved["metadata"]["answer_id"]
        assert saved["metadata"]["answer_id"] in {
            "../../outside-answer", "C:\\outside", "/absolute", "..", "CON", "tail.",
        }
    assert not (tmp_path / "outside-launch").exists()
    assert not (tmp_path / "outside-answer").exists()


async def test_concurrent_records_use_distinct_files_and_rows(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "qa.sqlite3")
    await store.migrate()
    await store.open()
    try:
        recorders = [
            AnswerTraceRecorder(tmp_path, "local", "shared-launch", store=store)
            for _ in range(2)
        ]
        await asyncio.gather(*(
            recorders[index % 2].record(
                answer_id="ans1", stage="model.call", call_id=f"call{index}",
                payload={"output": f"result {index}"},
            )
            for index in range(12)
        ))
        rows = await store.fetchall("SELECT * FROM answer_traces")
        assert len(rows) == 12
        files = list(recorders[0].trace_dir.rglob("*.json"))
        assert len(files) == 12
        assert len({row["payload_path"] for row in rows}) == 12
    finally:
        await store.close()


async def test_filesystem_failure_is_content_free_and_still_indexes_metadata(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    (tmp_path / "logs").write_text("block directory", encoding="utf-8")
    store = SQLiteStore(tmp_path / "qa.sqlite3")
    await store.migrate()
    await store.open()
    try:
        recorder = AnswerTraceRecorder(tmp_path, "local", "launch", store=store)
        with caplog.at_level(logging.WARNING):
            await recorder.record(
                answer_id="ans1", stage="prompt.built", payload={"prompt": "private prompt"},
            )
        row = await store.fetchone("SELECT * FROM answer_traces")
        assert row is not None
        assert row["payload_path"] is None
        assert "operation=payload" in caplog.text
        assert "private prompt" not in caplog.text
        assert "block directory" not in caplog.text
    finally:
        await store.close()


async def test_database_failure_does_not_abort_local_recording_or_leak_exception(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenStore:
        async def execute(self, sql, params):
            raise RuntimeError("private exception containing a secret")

    recorder = AnswerTraceRecorder(tmp_path, "local", "launch", store=BrokenStore())
    with caplog.at_level(logging.WARNING):
        await recorder.record(answer_id="ans1", stage="model.call", payload={"output": "ok"})
    assert len(list(recorder.trace_dir.rglob("*.json"))) == 1
    assert "operation=index error_type=RuntimeError" in caplog.text
    assert "private exception" not in caplog.text
    assert "secret" not in caplog.text


async def test_logging_handler_failure_does_not_block_indexing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from qa_infrastructure import tracing

    store = SQLiteStore(tmp_path / "qa.sqlite3")
    await store.migrate()
    await store.open()
    try:
        recorder = AnswerTraceRecorder(tmp_path, store=store)

        def broken_handler(*args, **kwargs):
            raise RuntimeError("private diagnostic detail")

        monkeypatch.setattr(tracing._LOG, "info", broken_handler)
        monkeypatch.setattr(tracing._LOG, "warning", broken_handler)
        await recorder.record(answer_id="ans1", stage="answer.started")
        assert await store.fetchone("SELECT * FROM answer_traces") is not None
    finally:
        await store.close()


async def test_database_without_migration_is_never_created_by_recorder(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "missing.sqlite3")
    recorder = AnswerTraceRecorder(tmp_path, store=store)
    await recorder.record(answer_id="ans1", stage="answer.started")
    assert not store.database_path.exists()
    assert not (tmp_path / "logs").exists()


def _symlink_directory(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except (NotImplementedError, OSError):
        if os.name == "nt":
            # Junctions do not need Windows' symbolic-link privilege; both must
            # be treated as links by recording and retention.
            result = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True, check=False,
            )
            if result.returncode == 0:
                return
        pytest.skip("directory symlinks and junctions are unavailable for this user")


async def test_payload_directory_symlink_is_not_followed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    _symlink_directory(tmp_path / "logs", outside)
    recorder = AnswerTraceRecorder(tmp_path, "local", "launch")
    with caplog.at_level(logging.WARNING):
        await recorder.record(answer_id="ans1", stage="model.call", payload={"text": "private"})
    assert list(outside.iterdir()) == []
    assert "operation=payload" in caplog.text


async def test_retention_removes_only_expired_owned_records_without_following_links(
    tmp_path: Path,
) -> None:
    recorder = AnswerTraceRecorder(tmp_path, "local", "launch", retention_days=1)
    owned = recorder.trace_root / "old-launch" / "ans1"
    owned.mkdir(parents=True)
    expired = owned / ("123_" + "a" * 32 + ".json")
    expired.write_text("{}", encoding="utf-8")
    recent = owned / ("123_" + "b" * 32 + ".json")
    recent.write_text("{}", encoding="utf-8")
    unknown = owned / "keep.json"
    unknown.write_text("keep", encoding="utf-8")
    unrelated = tmp_path / "logs" / "api.log"
    unrelated.write_text("keep", encoding="utf-8")
    old = time.time() - 3 * 86400
    for path in (expired, unknown, unrelated):
        os.utime(path, (old, old))
    await recorder.record(answer_id="ans2", stage="answer.started")
    assert not expired.exists()
    assert recent.exists()
    assert unknown.exists()
    assert unrelated.exists()


async def test_retention_does_not_follow_symlinked_launch(tmp_path: Path) -> None:
    recorder = AnswerTraceRecorder(tmp_path, "local", "launch", retention_days=1)
    recorder.trace_root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside_answer = outside / "ans1"
    outside_answer.mkdir(parents=True)
    expired = outside_answer / ("123_" + "a" * 32 + ".json")
    expired.write_text("keep", encoding="utf-8")
    old = time.time() - 3 * 86400
    os.utime(expired, (old, old))
    _symlink_directory(recorder.trace_root / "linked-launch", outside)
    await recorder.record(answer_id="ans1", stage="answer.started")
    assert expired.read_text(encoding="utf-8") == "keep"


def test_unknown_recorder_mode_fails_closed_without_writes(tmp_path: Path) -> None:
    original = list(tmp_path.iterdir())
    recorder = AnswerTraceRecorder(tmp_path, mode="unexpected")
    assert recorder.mode == "off"
    assert Settings().debug_trace == "off"
    assert list(tmp_path.iterdir()) == original
