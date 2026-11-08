"""Conversation persistence: sessions, idempotent answers and event replay."""

from __future__ import annotations

from pathlib import Path

import pytest

from qa_contracts.answers import (
    AnswerAcceptedV2,
    AnswerTerminal,
    Session,
    SubmitAnswer,
)
from qa_contracts.errors import Conflict, NotFound
from qa_contracts.models import (
    EffectiveInference,
    InferencePolicy,
    InferenceSelection,
)
from qa_contracts.selection import AutoSelection, HistoryPolicy
from qa_infrastructure.repositories import SQLiteConversationRepository
from qa_infrastructure.sqlite import SQLiteStore


@pytest.mark.asyncio
async def test_session_answer_and_event_replay_round_trip(tmp_path: Path) -> None:
    database = tmp_path / "var" / "qa.sqlite3"
    creating = SQLiteStore(database)
    await creating.migrate("head")
    await creating.close()
    store = SQLiteStore(database)
    await store.open()
    try:
        repository = SQLiteConversationRepository(store)
        selection = AutoSelection(max_kbs=1)
        session = await repository.create_session(
            Session(
                session_id="session-1",
                principal_id="p",
                selection=selection,
                scope_revision=1,
                history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
                inference=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                inference_revision=1,
            )
        )
        assert session.session_id == "session-1"
        loaded = await repository.get_session("session-1")
        assert loaded.selection == selection
        assert loaded.inference_revision == 1

        effective_inference = EffectiveInference(
            selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
            profile_revision="profile-r1",
            source="request",
        )
        answer = await repository.accept_answer(
            "session-1",
            SubmitAnswer(question="question"),
            selection,
            1,
            effective_inference,
            1,
            "key-1",
            "hash-1",
        )
        assert answer.status == AnswerTerminal.PENDING
        replay = await repository.accept_answer(
            "session-1",
            SubmitAnswer(question="question"),
            selection,
            1,
            effective_inference,
            1,
            "key-1",
            "hash-1",
        )
        assert replay.answer_id == answer.answer_id
        with pytest.raises(Conflict):
            await repository.accept_answer(
                "session-1",
                SubmitAnswer(question="question"),
                selection,
                1,
                effective_inference,
                1,
                "key-1",
                "different-hash",
            )

        event = AnswerAcceptedV2(
            answer_id=answer.answer_id,
            session_id="session-1",
            seq=1,
            scope_revision=1,
            inference_revision=1,
            binding_id=None,
            scope_id=None,
            data={},
        )
        await repository.append_event(answer.answer_id, event)
        events = await repository.read_events(answer.answer_id, 0, 10)
        assert [item.event for item in events] == ["answer.accepted"]
        turns = await repository.list_turns("session-1")
        assert len(turns) == 1 and turns[0].question == "question"
        with pytest.raises(NotFound):
            await repository.get_answer("missing")
    finally:
        await store.close()
