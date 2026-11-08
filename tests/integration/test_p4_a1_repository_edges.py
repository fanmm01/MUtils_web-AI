"""A1 repository and store edges not reached by the HTTP happy paths.

Each case asserts a durable outcome (row state, event row, rollback), never just
an exception type: these are the guards that stop a partial write from looking
like success.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from qa_contracts.answers import (
    Answer,
    AnswerTerminal,
    Session,
    SubmitAnswer,
)
from qa_contracts.errors import Conflict, NotFound, ValidationFailed
from qa_contracts.knowledge import KnowledgeBase, utc_now
from qa_contracts.models import (
    BindingOwner,
    CallResult,
    EffectiveInference,
    InferencePolicy,
    InferenceSelection,
    ModelCall,
    ModelRole,
)
from qa_contracts.operations import JobCommand, JobEvent, JobKind, JobState
from qa_contracts.selection import AutoSelection, HistoryPolicy
from qa_infrastructure.repositories import (
    SQLiteConversationRepository,
    SQLiteJobRepository,
    SQLiteKnowledgeRepository,
    SQLiteModelCallRepository,
)
from qa_infrastructure.sqlite import SQLiteStore


async def _open(path: Path) -> SQLiteStore:
    await SQLiteStore(path).migrate("head")
    store = SQLiteStore(path)
    await store.open()
    return store


async def test_store_reopens_once_and_rejects_statements_when_closed(tmp_path: Path) -> None:
    store = await _open(tmp_path / "var" / "qa.sqlite3")
    try:
        assert await store.open() is store
    finally:
        await store.close()
    with pytest.raises(RuntimeError, match="not open"):
        await store.fetchall("SELECT 1")
    with pytest.raises(RuntimeError, match="not open"):
        await store.execute("SELECT 1")


async def test_migration_failure_rolls_back_the_script(tmp_path: Path, monkeypatch) -> None:
    import qa_infrastructure.sqlite as module

    database = tmp_path / "var" / "qa.sqlite3"
    store = SQLiteStore(database)
    script = tmp_path / "broken.sql"
    script.write_text(
        "CREATE TABLE should_not_exist (id INTEGER PRIMARY KEY);\n"
        "INSERT INTO missing_table VALUES (1);",
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "_migration_files", lambda: [(1, script)])
    import sqlite3

    with pytest.raises(sqlite3.OperationalError):
        await store.migrate("head")

    connection = sqlite3.connect(database)
    try:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "should_not_exist" not in tables
        assert "schema_meta" in tables
    finally:
        connection.close()


async def test_migration_files_ignore_non_sql_and_non_numeric_names(tmp_path, monkeypatch) -> None:
    import qa_infrastructure.sqlite as module

    directory = tmp_path / "migrations"
    directory.mkdir()
    (directory / "001_initial.sql").write_text("CREATE TABLE one (id INTEGER);", encoding="utf-8")
    (directory / "readme.md").write_text("not a migration", encoding="utf-8")
    (directory / "backup_old.sql").write_text("SELECT 1;", encoding="utf-8")
    monkeypatch.setattr(module, "MIGRATIONS_DIR", directory)
    assert [path.name for _, path in module._migration_files()] == ["001_initial.sql"]
    missing = tmp_path / "missing"
    monkeypatch.setattr(module, "MIGRATIONS_DIR", missing)
    assert module._migration_files() == []


async def test_migration_target_skips_later_versions(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "var" / "qa.sqlite3")
    result = await store.migrate("1")
    assert result.version == 1
    assert result.applied == ["001_initial.sql"]
    assert "002_job_worker_lease.sql" in result.skipped


async def test_accept_answer_idempotency_and_missing_answer(tmp_path: Path) -> None:
    store = await _open(tmp_path / "var" / "qa.sqlite3")
    try:
        repository = SQLiteConversationRepository(store)
        session = Session(
            session_id="s1",
            principal_id="p",
            selection=AutoSelection(),
            scope_revision=1,
            history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
            inference=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
            inference_revision=1,
        )
        await repository.create_session(session)
        inference = EffectiveInference(
            selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
            profile_revision="r1",
            source="request",
        )
        with pytest.raises(NotFound):
            await repository.answer_execution("missing")
        answer = await repository.accept_answer(
            "s1", SubmitAnswer(question="q"), AutoSelection(), 1, inference, 1, "", ""
        )
        with pytest.raises(Conflict):
            await repository.finalize_answer(
                answer.answer_id, answer, AnswerTerminal.COMPLETED.value
            )
        with pytest.raises(NotFound):
            await repository.finalize_answer("missing", answer, "pending")
        with pytest.raises(NotFound):
            await repository.finalize_answer_with_event("missing", answer, "pending", None)
        cancelled = await repository.cancel_answer(
            answer.answer_id, AnswerTerminal.PENDING.value
        )
        assert cancelled.status == AnswerTerminal.CANCELLED
        with pytest.raises(Conflict):
            await repository.cancel_answer(answer.answer_id, AnswerTerminal.PENDING.value)
        with pytest.raises(NotFound):
            await repository._update_answer("missing", "pending", {})
    finally:
        await store.close()


async def test_finalize_answer_with_event_is_one_atomic_write(tmp_path: Path) -> None:
    from qa_contracts.answers import AnswerCancelledData, AnswerCancelledV2

    store = await _open(tmp_path / "var" / "qa.sqlite3")
    try:
        repository = SQLiteConversationRepository(store)
        answer = Answer(answer_id="a1", session_id="s1", question="q")
        inference = EffectiveInference(
            selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
            profile_revision="r1",
            source="request",
        )
        await repository.create_session(
            Session(
                session_id="s1",
                principal_id="p",
                selection=AutoSelection(),
                scope_revision=1,
                history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
                inference=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                inference_revision=1,
            )
        )
        stored = await repository.accept_answer(
            "s1", SubmitAnswer(question="q"), AutoSelection(), 1, inference, 1, "", ""
        )
        event = AnswerCancelledV2(
            answer_id=stored.answer_id,
            session_id="s1",
            seq=1,
            scope_revision=1,
            inference_revision=1,
            binding_id=None,
            scope_id=None,
            data=AnswerCancelledData(reason="cancelled"),
        )
        terminal = await repository.finalize_answer_with_event(
            stored.answer_id,
            stored.model_copy(update={"status": AnswerTerminal.CANCELLED}),
            AnswerTerminal.PENDING.value,
            event,
        )
        assert terminal.status == AnswerTerminal.CANCELLED
        assert [item.event for item in await repository.read_events(stored.answer_id, 0, 10)] == [
            "answer.cancelled"
        ]
        assert (await repository.get_answer(stored.answer_id)).status == AnswerTerminal.CANCELLED
        # The row and its segment were written by the same transaction.
        turns = await repository.list_turns("s1")
        assert len(turns) == 1
        assert await repository.find_idempotent("p", "answer", "missing") is None
        del answer
    finally:
        await store.close()


async def test_job_lease_and_event_cas_edges(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    store = await _open(tmp_path / "var" / "qa.sqlite3")
    try:
        jobs = SQLiteJobRepository(store)
        job = await jobs.enqueue(
            JobCommand(kind=JobKind.IMPORT, payload={"source_id": "missing"}), "edge-1"
        )
        with pytest.raises(NotFound):
            await jobs.get("missing")
        with pytest.raises(NotFound):
            await jobs.payload("missing")
        claimed = await jobs.claim(
            JobKind.IMPORT.value, "worker-a", datetime.now(UTC) + timedelta(seconds=30)
        )
        assert claimed is not None
        assert await jobs.claim(
            JobKind.IMPORT.value, "worker-b", datetime.now(UTC) + timedelta(seconds=30)
        ) is None
        assert await jobs.renew_lease(job.job_id, "worker-b", datetime.now(UTC)) is False
        assert await jobs.renew_lease(job.job_id, "worker-a", datetime.now(UTC)) is True
        with pytest.raises(Conflict):
            await jobs.update(
                claimed.model_copy(update={"state": JobState.SUCCEEDED}), claimed.revision + 1
            )
        with pytest.raises(Conflict):
            await jobs.update_with_event(
                claimed.model_copy(update={"state": JobState.SUCCEEDED}),
                claimed.revision,
                JobEvent(job_id=job.job_id, seq=1, event="job.completed"),
                worker_id="worker-b",
            )
        # A live lease cannot be written without identifying its owner.
        with pytest.raises(Conflict, match="worker identity is required"):
            await jobs.update_with_event(
                claimed.model_copy(update={"state": JobState.SUCCEEDED}),
                claimed.revision,
                JobEvent(job_id=job.job_id, seq=1, event="job.completed"),
            )
        # A cancel-requested job only accepts the two honest terminal states.
        cancel_requested = await jobs.update(
            claimed.model_copy(update={"state": JobState.CANCEL_REQUESTED}),
            claimed.revision,
        )
        with pytest.raises(Conflict, match="cancellation is pending"):
            await jobs.update_with_event(
                cancel_requested.model_copy(update={"state": JobState.SUCCEEDED}),
                cancel_requested.revision,
                JobEvent(job_id=job.job_id, seq=2, event="job.completed"),
                worker_id="worker-a",
            )
        cancelled = await jobs.update_with_event(
            cancel_requested.model_copy(
                update={"state": JobState.CANCELLED, "worker_id": None, "lease_until": None}
            ),
            cancel_requested.revision,
            JobEvent(job_id=job.job_id, seq=3, event="job.cancelled"),
            worker_id="worker-a",
        )
        assert cancelled.state == JobState.CANCELLED
        with pytest.raises(Conflict):
            await jobs.update_with_event(
                cancelled, cancelled.revision + 5, JobEvent(job_id=job.job_id, seq=4,
                                                              event="job.completed")
            )
        with pytest.raises(NotFound):
            await jobs.update_with_event(
                cancelled.model_copy(update={"job_id": "missing"}),
                cancelled.revision,
                JobEvent(job_id="missing", seq=1, event="job.completed"),
            )
    finally:
        await store.close()


async def test_model_call_finish_and_unknown_guards(tmp_path: Path) -> None:
    store = await _open(tmp_path / "var" / "qa.sqlite3")
    try:
        calls = SQLiteModelCallRepository(store)
        owner = BindingOwner(owner_kind="answer", owner_id="a1")
        call = ModelCall(call_id="c1", owner=owner, role=ModelRole.GENERATOR, step=0)
        await calls.begin(call)
        with pytest.raises(ValidationFailed):
            await calls.finish(
                "c1", CallResult(call_id="wrong", outcome="ok"), "started"
            )
        with pytest.raises(ValidationFailed):
            await calls.finish(
                "c1", CallResult(call_id="c1", outcome="unknown"), "started"
            )
        finished = await calls.finish(
            "c1", CallResult(call_id="c1", outcome="ok", output_tokens=4), "started"
        )
        assert finished.call_id == "c1"
        with pytest.raises(Conflict):
            await calls.finish("c1", CallResult(call_id="c1", outcome="ok"), "started")
        with pytest.raises(NotFound):
            await calls.finish("missing", CallResult(call_id="missing", outcome="ok"), "started")
        with pytest.raises(NotFound):
            await calls.get("missing")
        unknown_call = ModelCall(
            call_id="c2", owner=owner, role=ModelRole.GENERATOR, step=1
        )
        await calls.begin(unknown_call)
        await calls.mark_unknown("c2", "cancelled")
        assert (await calls.mark_unknown("c2", "again")).call_id == "c2"
        with pytest.raises(Conflict):
            await calls.mark_unknown("c1", "done call")
        with pytest.raises(NotFound):
            await calls.mark_unknown("missing", "reason")
        summary = await calls.summarize(owner)
        assert summary.calls == 2 and summary.output_tokens == 4
    finally:
        await store.close()


async def test_knowledge_pagination_and_missing_update(tmp_path: Path) -> None:
    store = await _open(tmp_path / "var" / "qa.sqlite3")
    try:
        knowledge = SQLiteKnowledgeRepository(store)
        with pytest.raises(ValueError):
            await knowledge.list(limit=0)
        for index in range(3):
            await knowledge.create(
                KnowledgeBase(
                    kb_id=f"kb{index}", name=f"kb{index}", etag="e1", updated_at=utc_now()
                )
            )
        first = await knowledge.list(limit=2)
        assert len(first.items) == 2 and first.next_cursor == "kb1"
        rest = await knowledge.list(limit=2, cursor=first.next_cursor)
        assert [item.kb_id for item in rest.items] == ["kb2"]
        with pytest.raises(NotFound):
            await knowledge.delete("missing", "e1")
        with pytest.raises(NotFound):
            await knowledge.put(
                KnowledgeBase(
                    kb_id="missing", name="x", etag="e2", updated_at=utc_now()
                ),
                "e1",
            )

    finally:
        await store.close()


def test_sync_entry_points_are_reusable_across_event_loops(tmp_path: Path) -> None:
    """A repository call from a fresh loop must not inherit a dead lock."""
    path = tmp_path / "var" / "qa.sqlite3"

    async def first() -> None:
        store = await _open(path)
        try:
            await SQLiteKnowledgeRepository(store).create(
                KnowledgeBase(kb_id="kb1", name="kb", etag="e1", updated_at=utc_now())
            )
        finally:
            await store.close()

    async def second() -> str:
        store = SQLiteStore(path)
        await store.open()
        try:
            return (await SQLiteKnowledgeRepository(store).get("kb1")).name
        finally:
            await store.close()

    asyncio.run(first())
    assert asyncio.run(second()) == "kb"
