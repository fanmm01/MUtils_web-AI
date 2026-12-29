"""P4-A1: conversation-service guards and cancellation without a live task.

These are unit-level edges of the durable answer lifecycle. They use a fake
repository so each guard is exercised deterministically; the HTTP-level paths
are covered by ``test_a1_async_answers.py`` and the closed-loop test.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from qa_contracts.answers import Answer, AnswerTerminal, Session, SubmitAnswer
from qa_contracts.errors import NotFound, PermissionDenied, ProviderUnavailable
from qa_contracts.models import AccessScope, InferencePolicy, InferenceSelection
from qa_contracts.operations import Principal
from qa_contracts.selection import AutoSelection, HistoryPolicy
from qa_service.conversations import ConversationService


def run(awaitable):  # type: ignore[no-untyped-def]
    return asyncio.run(awaitable)


class FakeRepository:
    def __init__(self) -> None:
        self.answers: dict[str, Answer] = {}
        self.sessions: dict[str, Session] = {}
        self.events: list[Any] = []
        self.segments: list[tuple[str, str, Any, Answer]] = []

    async def get_answer(self, answer_id):
        if answer_id not in self.answers:
            raise NotFound("answer")
        return self.answers[answer_id]

    async def get_session(self, session_id):
        if session_id not in self.sessions:
            raise NotFound("session")
        return self.sessions[session_id]

    async def read_events(self, answer_id, after, limit):
        return [event for event in self.events if event.seq > after][:limit]

    async def cancel_answer(self, answer_id, expected_state):
        answer = self.answers[answer_id]
        if answer.status.value != expected_state:
            from qa_contracts.errors import Conflict

            raise Conflict(f"answer state {expected_state}", answer.status.value)
        updated = answer.model_copy(update={"status": AnswerTerminal.CANCELLED})
        self.answers[answer_id] = updated
        return updated

    async def answer_execution(self, answer_id):
        return {"binding_id": None, "access": None, "scope_revision": 3, "inference_revision": 4}

    async def append_event(self, answer_id, event):
        self.events.append(event)
        return event

    async def set_answer_segment(self, answer_id, segment_id, scope, result):
        self.segments.append((answer_id, segment_id, scope, result))

    async def find_idempotent(self, principal_id, operation, key):
        return None

    async def list_turns(self, session_id):
        return []

    async def update_selection(self, session_id, selection, history_policy, expected):
        raise NotImplementedError("not needed by these edge tests")

    async def update_inference(self, session_id, inference, expected):
        raise NotImplementedError("not needed by these edge tests")

    async def accept_answer(self, *args, **kwargs):
        raise AssertionError("accept_answer must not be reached by these edge tests")


def _session(principal: str = "owner") -> Session:
    return Session(
        session_id="s1",
        principal_id=principal,
        selection=AutoSelection(),
        scope_revision=1,
        history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
        inference=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
        inference_revision=1,
    )


def _answer(status: AnswerTerminal = AnswerTerminal.PENDING) -> Answer:
    return Answer(answer_id="a1", session_id="s1", question="q", status=status)


def _service(repository: FakeRepository, **kwargs) -> ConversationService:
    return ConversationService(
        repository=repository,
        qa_service=kwargs.pop("qa_service", None),
        evidence_reader=kwargs.pop("evidence_reader", None),
        knowledge_repository=kwargs.pop("knowledge_repository", None),
        model_service=kwargs.pop("model_service", None),
        tasks=kwargs.pop("tasks", {}),
        access=kwargs.pop("access", {}),
        snapshot_reader=kwargs.pop("snapshot_reader", None),
        citation_resolver=kwargs.pop("citation_resolver", None),
    )


def test_cancel_a_finished_answer_is_a_no_op() -> None:
    repository = FakeRepository()
    repository.sessions["s1"] = _session()
    repository.answers["a1"] = _answer(AnswerTerminal.COMPLETED)
    result = run(_service(repository).cancel("a1", Principal(principal_id="owner")))
    assert result.status == AnswerTerminal.COMPLETED
    assert repository.events == []


def test_cancel_without_a_live_task_persists_a_terminal_event() -> None:
    repository = FakeRepository()
    repository.sessions["s1"] = _session()
    repository.answers["a1"] = _answer()
    result = run(_service(repository).cancel("a1", Principal(principal_id="owner")))
    assert result.status == AnswerTerminal.CANCELLED
    assert [event.event for event in repository.events] == ["answer.cancelled"]
    event = repository.events[0]
    # Revisions come from the frozen execution row, not from the session now.
    assert (event.scope_revision, event.inference_revision) == (3, 4)


def test_cancel_does_not_add_a_second_terminal_event() -> None:
    repository = FakeRepository()
    repository.sessions["s1"] = _session()
    repository.answers["a1"] = _answer()

    from qa_contracts.answers import AnswerCancelledData, AnswerCancelledV2

    repository.events.append(
        AnswerCancelledV2(
            answer_id="a1",
            session_id="s1",
            seq=1,
            scope_revision=3,
            inference_revision=4,
            binding_id=None,
            scope_id=None,
            data=AnswerCancelledData(reason="x"),
        )
    )
    run(_service(repository).cancel("a1", Principal(principal_id="owner")))
    assert len(repository.events) == 1


def test_another_principal_cannot_cancel_or_read_an_answer() -> None:
    repository = FakeRepository()
    repository.sessions["s1"] = _session()
    repository.answers["a1"] = _answer()
    service = _service(repository)
    for call in (
        lambda: service.cancel("a1", Principal(principal_id="viewer")),
        lambda: service.get_answer("a1", Principal(principal_id="viewer")),
        lambda: service.answer_events("a1", Principal(principal_id="viewer")),
    ):
        with pytest.raises(PermissionDenied):
            run(call())


def test_citation_detail_requires_a_matching_citation_and_resolver() -> None:
    from qa_contracts.selection import PinnedKBTarget, ResolvedScope

    repository = FakeRepository()
    repository.sessions["s1"] = _session()
    repository.answers["a1"] = _answer(AnswerTerminal.COMPLETED).model_copy(
        update={"resolved_scope": ResolvedScope(
            scope_id="sc1", targets=[PinnedKBTarget(kb_id="kb1", version_id="v1")]
        )}
    )
    service = _service(repository)
    with pytest.raises(NotFound):
        run(
            service.get_citation("a1", "missing", Principal(principal_id="owner"), AccessScope(
                principal_id="owner", kb_ids=["kb1"]
            ))
        )


def test_accept_requires_an_access_scope_before_persisting() -> None:
    repository = FakeRepository()
    repository.sessions["s1"] = _session()
    service = _service(repository, qa_service=object())
    with pytest.raises(PermissionDenied):
        run(
            service.accept(
                "s1", SubmitAnswer(question="q"), Principal(principal_id="owner"),
                {"principal_id": "owner"},
            )
        )


def test_accept_requires_a_qa_service_and_a_profile() -> None:
    repository = FakeRepository()
    repository.sessions["s1"] = _session()
    with pytest.raises(NotFound):
        run(
            _service(repository).accept(
                "s1", SubmitAnswer(question="q"), Principal(principal_id="owner"),
                AccessScope(principal_id="owner", kb_ids=["kb1"]),
            )
        )
    service = _service(repository, qa_service=object())
    authorized_scope = AccessScope(
        principal_id="owner",
        kb_ids=["kb1"],
        allowed_policies=[InferencePolicy.LOCAL_ONLY],
        allowed_profile_ids=["p1"],
    )
    # No profile AND no runtime: the message must name the runtime state, not
    # the profile, because that is the actionable missing piece.
    with pytest.raises(ProviderUnavailable, match="model runtime"):
        run(
            service.accept(
                "s1", SubmitAnswer(question="q"), Principal(principal_id="owner"),
                authorized_scope,
            )
        )
    with pytest.raises(ProviderUnavailable, match="model runtime"):
        run(
            service.accept(
                "s1",
                SubmitAnswer(question="q", inference=InferenceSelection(profile_id="p1")),
                Principal(principal_id="owner"),
                authorized_scope,
            )
        )


def test_preview_selection_requires_a_qa_service() -> None:
    repository = FakeRepository()
    service = _service(repository)
    with pytest.raises(NotFound):
        run(
            service.preview_selection(
                __import__("qa_contracts.selection", fromlist=["SelectionPreviewRequest"])
                .SelectionPreviewRequest(question="q", selection=AutoSelection()),
                Principal(principal_id="owner"),
                AccessScope(principal_id="owner", kb_ids=["kb1"]),
            )
        )


def test_catalog_rejects_a_client_supplied_scope_object() -> None:
    repository = FakeRepository()
    service = _service(repository)
    with pytest.raises(PermissionDenied):
        run(
            service.catalog(
                __import__("qa_contracts.selection", fromlist=["CatalogQuery"]).CatalogQuery(),
                Principal(principal_id="owner"),
                {"kb_ids": ["kb1"]},
            )
        )


def test_catalog_without_a_knowledge_repository_fails_closed() -> None:
    from qa_contracts.errors import FeatureNotImplemented
    from qa_contracts.selection import CatalogQuery

    repository = FakeRepository()
    service = _service(repository)
    with pytest.raises(FeatureNotImplemented):
        run(
            service.catalog(
                CatalogQuery(),
                Principal(principal_id="owner"),
                AccessScope(principal_id="owner", kb_ids=["kb1"]),
            )
        )


def test_history_selection_and_inference_require_the_session_owner() -> None:
    from qa_contracts.models import UpdateSessionInference
    from qa_contracts.selection import (
        AutoSelection,
        SessionSelection,
        UpdateSessionSelection,
    )

    repository = FakeRepository()
    repository.sessions["s1"] = _session()
    service = _service(repository)
    owner = Principal(principal_id="owner")
    viewer = Principal(principal_id="viewer")
    assert run(service.history("s1", owner)) == []
    current = run(service.get_selection("s1", owner))
    assert isinstance(current, SessionSelection)
    assert run(service.get_inference("s1", owner)).inference_revision == 1
    for action in (
        lambda: service.history("s1", viewer),
        lambda: service.get_selection("s1", viewer),
        lambda: service.update_selection(
            "s1",
            UpdateSessionSelection(selection=AutoSelection(), expected_scope_revision=1),
            viewer,
        ),
    ):
        with pytest.raises(PermissionDenied):
            run(action())

    with pytest.raises(NotImplementedError):
        # The fake has no update methods; a real repository CAS error would
        # surface, not be swallowed into a fabricated revision.
        run(
            service.update_selection(
                "s1",
                UpdateSessionSelection(selection=AutoSelection(), expected_scope_revision=1),
                owner,
            )
        )
    with pytest.raises(NotImplementedError):
        run(
            service.update_inference(
                "s1",
                UpdateSessionInference(
                    inference=InferenceSelection(), expected_inference_revision=1
                ),
                owner,
            )
        )


def test_create_session_requires_a_principal() -> None:
    from qa_contracts.answers import CreateSession

    repository = FakeRepository()

    async def create_session(session):
        repository.sessions[session.session_id] = session
        return session

    repository.create_session = create_session  # type: ignore[attr-defined]
    service = _service(repository)
    with pytest.raises(PermissionDenied):
        run(service.create(CreateSession(), {"principal_id": "x"}))
    created = run(service.create(CreateSession(), Principal(principal_id="owner")))
    assert created.principal_id == "owner"
    assert created.scope_revision == 1


def test_start_is_idempotent_for_a_live_task() -> None:
    repository = FakeRepository()

    class _Task:
        def done(self) -> bool:
            return False

        def add_done_callback(self, callback) -> None:
            self.callback = callback

    first = _Task()
    tasks = {"a1": first}
    service = _service(repository, tasks=tasks)
    service.start("a1", AccessScope(principal_id="owner", kb_ids=["kb1"]))
    assert tasks["a1"] is first


def test_cancel_awaits_a_live_task_and_swallows_its_error() -> None:
    from qa_contracts.answers import AnswerTerminal

    repository = FakeRepository()
    repository.sessions["s1"] = _session()
    repository.answers["a1"] = _answer()

    class _Task:
        def __init__(self, error: BaseException) -> None:
            self.error = error
            self.cancelled = False

        def done(self) -> bool:
            return False

        def cancel(self) -> None:
            self.cancelled = True

        def __await__(self):
            async def finish():
                raise self.error

            return finish().__await__()

    for error in (__import__("asyncio").CancelledError(), RuntimeError("boom")):
        task = _Task(error)
        repository.answers["a1"] = _answer()
        repository.events.clear()
        service = _service(repository, tasks={"a1": task})
        result = asyncio.run(service.cancel("a1", Principal(principal_id="owner")))
        assert task.cancelled
        # The task never entered execute(), so it wrote nothing; cancel() must
        # persist the terminal state itself (F9: it used to stay ``pending``).
        assert result.status == AnswerTerminal.CANCELLED
        assert repository.answers["a1"].status == AnswerTerminal.CANCELLED
        assert [event.event for event in repository.events] == ["answer.cancelled"]


def test_carry_user_questions_crosses_segments_only_with_the_carry_policy() -> None:
    """C1: an explicit carry policy keeps *questions* from authorized segments."""
    from qa_contracts.answers import PinnedTurn
    from qa_contracts.models import EffectiveInference
    from qa_contracts.selection import PinnedKBTarget, ResolvedScope
    from qa_service.conversations import _carry_user_questions

    scope = ResolvedScope(
        scope_id="scope-a", targets=[PinnedKBTarget(kb_id="kb1", version_id="v1")]
    )
    inference = EffectiveInference(
        selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
        profile_revision="r1",
        source="request",
    )
    other_scope = ResolvedScope(
        scope_id="scope-b", targets=[PinnedKBTarget(kb_id="kb2", version_id="v2")]
    )

    def turn(answer_id: str, segment: str, question: str, resolved) -> PinnedTurn:
        return PinnedTurn(
            turn_id=answer_id,
            answer_id=answer_id,
            question=question,
            answer_text="old answer",
            terminal=AnswerTerminal.COMPLETED,
            scope_revision=1,
            inference_revision=1,
            resolved_scope=resolved,
            effective_inference=inference,
            binding_id="b1",
            segment_id=segment,
        )

    current = turn("a1", "seg-current", "本轮问题", scope)
    old = turn("a2", "seg-old", "上一轮问题", other_scope)
    access = AccessScope(principal_id="owner", kb_ids=["kb1", "kb2"])

    carried = _carry_user_questions(
        [current, old],
        [current],
        "seg-current",
        access,
        session_history_policy=HistoryPolicy.CARRY_USER_QUESTIONS,
    )
    assert carried == ["上一轮问题"]

    # The default policy never carries anything across a scope change.
    assert (
        _carry_user_questions(
            [current, old],
            [current],
            "seg-current",
            access,
            session_history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
        )
        == []
    )
    # A revoked base's question is dropped even under the carry policy.
    narrowed = AccessScope(principal_id="owner", kb_ids=["kb1"])
    assert (
        _carry_user_questions(
            [current, old],
            [current],
            "seg-current",
            narrowed,
            session_history_policy=HistoryPolicy.CARRY_USER_QUESTIONS,
        )
        == []
    )
    # Current-segment turns are not duplicated into the carried list.
    assert (
        _carry_user_questions(
            [current],
            [current],
            "seg-current",
            access,
            session_history_policy=HistoryPolicy.CARRY_USER_QUESTIONS,
        )
        == []
    )
