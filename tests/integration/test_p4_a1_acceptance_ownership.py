"""P4-A1 acceptance regressions kept separate from other owners' test files."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient


def test_kb_list_filters_before_paging_and_get_denies_ungranted(api: TestClient) -> None:
    a = api.post("/v1/kbs", json={"name": "allowed-a"}).json()
    b = api.post("/v1/kbs", json={"name": "private-b"}).json()
    c = api.post("/v1/kbs", json={"name": "allowed-c"}).json()
    grant = [a["kb_id"], c["kb_id"]]
    api.app.state.container.authorized_kb_ids = grant

    denied = api.get(f"/v1/kbs/{b['kb_id']}")
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "PERMISSION_DENIED"

    first = api.get("/v1/kbs", params={"limit": 1})
    assert first.status_code == 200, first.text
    assert len(first.json()["items"]) == 1
    assert first.json()["items"][0]["kb_id"] in grant
    cursor = first.json()["next_cursor"]
    assert cursor
    second = api.get("/v1/kbs", params={"limit": 1, "cursor": cursor})
    assert second.status_code == 200, second.text
    seen = [first.json()["items"][0]["kb_id"], second.json()["items"][0]["kb_id"]]
    assert set(seen) == set(grant)
    assert second.json()["next_cursor"] is None
    assert api.get(f"/v1/kbs/{a['kb_id']}").status_code == 200
    assert b["name"] not in str(first.json()) + str(second.json())


def test_an_answer_without_a_pinned_kb_cannot_claim_an_authorized_base(api) -> None:
    """A refusal that never pinned a KB has no origin to attach a supplement to.

    Both a and b are published and inside the current grant, so a check that
    only looks at the grant would accept either one; the answer names neither.
    """
    import asyncio

    from qa_contracts.answers import AnswerTerminal, Session, SubmitAnswer
    from qa_contracts.models import EffectiveInference, InferencePolicy, InferenceSelection
    from qa_contracts.selection import AutoSelection, HistoryPolicy

    def publish(name: str, text: str) -> tuple[dict, dict]:
        kb = api.post("/v1/kbs", json={"name": name}).json()
        api.post(
            f"/v1/kbs/{kb['kb_id']}/documents",
            json={"kb_id": kb["kb_id"], "title": name, "text": text},
        )
        version = api.get(f"/v1/kbs/{kb['kb_id']}/versions").json()[-1]
        snapshot = api.get(f"/v1/versions/{version['version_id']}").json()
        return snapshot, kb

    first, first_kb = publish("authored-a", "安装步骤：运行安装程序。")
    second, second_kb = publish("authored-b", "回滚步骤：先停止服务。")
    api.app.state.container.authorized_kb_ids = [first_kb["kb_id"], second_kb["kb_id"]]

    repository = api.app.state.container.conversations
    session = asyncio.run(
        repository.create_session(
            Session(
                session_id="no-origin",
                principal_id="local-operator",
                selection=AutoSelection(),
                scope_revision=1,
                history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
                inference=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                inference_revision=1,
            )
        )
    )
    answer = asyncio.run(
        repository.accept_answer(
            session.session_id,
            SubmitAnswer(question="未绑定库的问题"),
            AutoSelection(),
            1,
            EffectiveInference(
                selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                profile_revision="r1",
                source="request",
            ),
            1,
            "",
            "",
        )
    )
    asyncio.run(
        repository.finalize_answer(
            answer.answer_id,
            answer.model_copy(
                update={"status": AnswerTerminal.REFUSED, "refusal_reason": "no_match"}
            ),
            AnswerTerminal.PENDING.value,
        )
    )
    feedback = api.post(
        f"/v1/answers/{answer.answer_id}/feedback", json={"rating": "dislike"}
    )
    assert feedback.status_code == 201, feedback.text
    issue = api.get("/v1/issues").json()[0]

    for snapshot in (first, second):
        reaction = api.patch(
            f"/v1/issues/{issue['issue_id']}",
            json={
                "status": "resolved",
                "note": "linked an authorized base",
                "linked_version_id": snapshot["version_id"],
                "linked_revision_id": next(iter(snapshot["document_revisions"].values())),
            },
        )
        assert reaction.status_code == 422, reaction.text
        assert reaction.json()["error"]["code"] == "VALIDATION_FAILED"
    assert api.get(f"/v1/issues/{issue['issue_id']}").json()["status"] == "open"


def test_a_refused_answer_opens_an_issue_without_user_feedback(api) -> None:
    """Course item 7: a question that could not be answered must be recorded.

    No feedback request is sent here. The refusal itself creates the issue, and
    replaying the same terminal event must not create a second one.
    """
    import asyncio
    import uuid

    from qa_contracts.answers import (
        AnswerRefusedData,
        AnswerRefusedV2,
        AnswerTerminal,
        Session,
        SubmitAnswer,
    )
    from qa_contracts.models import EffectiveInference, InferencePolicy, InferenceSelection
    from qa_contracts.operations import FeedbackSource
    from qa_contracts.selection import AutoSelection, HistoryPolicy

    # Any business request opens the store on the TestClient's event loop; the
    # repository object only exists after that (the same rule the app follows).
    assert api.get("/v1/kbs").status_code == 200
    repository = api.app.state.container.conversations
    assert repository is not None
    session = asyncio.run(
        repository.create_session(
            Session(
                session_id="refusal-auto",
                principal_id="local-operator",
                selection=AutoSelection(),
                scope_revision=1,
                history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
                inference=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                inference_revision=1,
            )
        )
    )
    answer = asyncio.run(
        repository.accept_answer(
            session.session_id,
            SubmitAnswer(question="完全没有答案的问题"),
            AutoSelection(),
            1,
            EffectiveInference(
                selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                profile_revision="r1",
                source="request",
            ),
            1,
            "",
            "",
        )
    )

    async def refuse_once(reason: str) -> None:
        existing = await repository.read_events(answer.answer_id, 0, 100)
        event = AnswerRefusedV2(
            answer_id=answer.answer_id,
            session_id=session.session_id,
            seq=(existing[-1].seq if existing else 0) + 1,
            scope_revision=1,
            inference_revision=1,
            binding_id=None,
            scope_id=None,
            data=AnswerRefusedData(reason=reason),
        )
        await repository.finalize_answer_with_event(
            answer.answer_id,
            answer.model_copy(
                update={"status": AnswerTerminal.REFUSED, "refusal_reason": reason}
            ),
            AnswerTerminal.PENDING.value,
            event,
            unanswered_issue={
                "issue_id": f"issue_{uuid.uuid4().hex}",
                "question": answer.question,
                "source": FeedbackSource.REFUSED_ANSWER,
            },
        )

    for reason in ("no_match", "no_evidence", "refused"):
        if reason != "no_match":
            asyncio.run(repository._update_answer(
                answer.answer_id, "refused",
                {"status": AnswerTerminal.PENDING},
            ))
        asyncio.run(refuse_once(reason))
        issues = [
            item
            for item in api.get("/v1/issues").json()
            if item["answer_id"] == answer.answer_id
        ]
        assert len(issues) == 1, (reason, issues)
        assert issues[0]["source"] == FeedbackSource.REFUSED_ANSWER.value
        assert issues[0]["question"] == "完全没有答案的问题"
    assert "feedback_id" not in issues[0] or issues[0]["feedback_id"] is None

    # Replaying the same terminal write cannot create a second issue.
    asyncio.run(repository._update_answer(
        answer.answer_id, "refused", {"status": AnswerTerminal.PENDING},
    ))
    asyncio.run(refuse_once("no_match"))
    assert len(
        [
            item
            for item in api.get("/v1/issues").json()
            if item["answer_id"] == answer.answer_id
        ]
    ) == 1

    # A viewer without the operator role cannot read the auto-created issue.
    from qa_contracts.operations import Principal
    from qa_service.deps import get_principal

    api.app.dependency_overrides[get_principal] = lambda: Principal(
        principal_id="viewer", is_admin=False
    )
    try:
        assert api.get("/v1/issues").status_code == 403
    finally:
        api.app.dependency_overrides.clear()

    # A completed answer never creates an issue on its own.
    completed = asyncio.run(
        repository.accept_answer(
            session.session_id,
            SubmitAnswer(question="能被回答的问题"),
            AutoSelection(),
            1,
            EffectiveInference(
                selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
                profile_revision="r1",
                source="request",
            ),
            1,
            "",
            "",
        )
    )
    assert all(
        item["answer_id"] != completed.answer_id for item in api.get("/v1/issues").json()
    )


@pytest.mark.asyncio
async def test_upload_batch_bytes_require_the_kb_grant(api) -> None:
    """Knowing a source/batch id is not authorization (W13)."""
    kb = api.post("/v1/kbs", json={"name": "upload-guard"}).json()
    source = api.post(
        f"/v1/kbs/{kb['kb_id']}/sources",
        json={
            "source_id": "src_upload",
            "kb_id": kb["kb_id"],
            "kind": "upload",
            "root_id": "upload",
            "display_name": "upload",
            "revision": "r1",
        },
    )
    assert source.status_code == 201, source.text
    manifest = {
        "source_id": "src_upload",
        "selection": {"relative_paths": ["a.md"]},
        "files": [
            {"relative_path": "a.md", "digest": "0" * 64, "size": 1}
        ],
    }
    # Authorized while the grant still contains the KB.
    started = api.post("/v1/uploads", json=manifest)
    assert started.status_code == 202, started.text
    batch_id = started.json()["batch_id"]

    api.app.state.container.authorized_kb_ids = []
    other = api.post("/v1/kbs", json={"name": "other-grant"}).json()
    api.app.state.container.authorized_kb_ids = [other["kb_id"]]
    try:
        denied_begin = api.post("/v1/uploads", json=manifest)
        assert denied_begin.status_code == 403, denied_begin.text
        denied_write = api.put(
            f"/v1/uploads/{batch_id}/files",
            params={"relative_path": "a.md"},
            content=b"x",
            headers={"Content-Type": "application/octet-stream"},
        )
        assert denied_write.status_code == 403, denied_write.text
        denied_complete = api.post(f"/v1/uploads/{batch_id}/complete")
        assert denied_complete.status_code == 403, denied_complete.text
    finally:
        api.app.state.container.authorized_kb_ids = []


@pytest.mark.asyncio
async def test_an_explicit_grant_does_not_hydrate_the_catalog(api) -> None:
    """A1-12: the explicit allow-list is complete; no per-request full scan."""
    from qa_service.deps import _granted_kb_ids

    first = api.post("/v1/kbs", json={"name": "grant-a"}).json()
    api.post("/v1/kbs", json={"name": "grant-b"})
    container = api.app.state.container
    container.authorized_kb_ids = [first["kb_id"]]

    kb_ids, from_explicit = await _granted_kb_ids(container)
    assert from_explicit is True
    assert kb_ids == [first["kb_id"]]

    # Revocation takes effect on the next call; nothing is cached across it.
    container.authorized_kb_ids = [first["kb_id"], "kb_extra"]
    kb_ids, _ = await _granted_kb_ids(container)
    assert kb_ids == [first["kb_id"], "kb_extra"]


@pytest.mark.asyncio
async def test_an_explicit_grant_page_is_filtered_in_sql(api) -> None:
    allowed = api.post("/v1/kbs", json={"name": "visible"}).json()
    api.post("/v1/kbs", json={"name": "hidden"})
    api.app.state.container.authorized_kb_ids = [allowed["kb_id"]]
    page = api.get("/v1/kbs", params={"limit": 50}).json()
    assert [item["kb_id"] for item in page["items"]] == [allowed["kb_id"]]
    assert page["next_cursor"] is None


@pytest.mark.asyncio
async def test_an_issue_page_uses_a_constant_number_of_queries(store) -> None:
    """A page must not re-read each issue separately (the A1-11 N+1)."""
    from qa_contracts.operations import Issue, IssueQuery
    from qa_infrastructure.repositories import SQLiteFeedbackRepository

    repository = SQLiteFeedbackRepository(store)
    for index in range(205):
        await repository.create_issue(
            Issue(
                issue_id=f"issue_{index:04d}",
                answer_id=f"answer_{index}",
                question=f"q{index}",
                revision=0,
            )
        )

    statements: list[str] = []

    async def count_for(limit: int) -> list[str]:
        statements.clear()
        original = store._execute

        def counting(sql, params=()):  # noqa: ANN001, ANN202
            statements.append(sql)
            return original(sql, params)

        store._execute = counting  # type: ignore[method-assign]
        try:
            page = await repository.list_issues(IssueQuery(limit=limit))
        finally:
            store._execute = original  # type: ignore[method-assign]
        assert len(page.items) == limit
        return list(statements)

    small = await count_for(1)
    medium = await count_for(50)
    large = await count_for(200)
    assert len(small) == len(medium) == len(large) == 1, (small, medium, large)
    selects = [sql for sql in large if sql.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 1, large


@pytest.mark.asyncio
async def test_a_refusal_issue_rolls_back_with_its_terminal_row(store) -> None:
    """The issue and the refused answer are one atomic write on real SQLite."""
    import uuid

    from qa_contracts.answers import (
        AnswerRefusedData,
        AnswerRefusedV2,
        AnswerTerminal,
        Session,
        SubmitAnswer,
    )
    from qa_contracts.models import EffectiveInference, InferencePolicy, InferenceSelection
    from qa_contracts.operations import FeedbackSource
    from qa_contracts.selection import AutoSelection, HistoryPolicy
    from qa_infrastructure.repositories import SQLiteConversationRepository

    repository = SQLiteConversationRepository(store)
    await repository.create_session(
        Session(
            session_id="refusal-atomic",
            principal_id="p",
            selection=AutoSelection(),
            scope_revision=1,
            history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
            inference=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
            inference_revision=1,
        )
    )
    answer = await repository.accept_answer(
        "refusal-atomic",
        SubmitAnswer(question="无人回答的问题"),
        AutoSelection(),
        1,
        EffectiveInference(
            selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
            profile_revision="r1",
            source="request",
        ),
        1,
        "",
        "",
    )
    await store.execute(
        "CREATE TRIGGER reject_issue BEFORE INSERT ON issues "
        f"WHEN NEW.answer_id = '{answer.answer_id}' "
        "BEGIN SELECT RAISE(ABORT, 'injected issue failure'); END"
    )
    event = AnswerRefusedV2(
        answer_id=answer.answer_id,
        session_id="refusal-atomic",
        seq=1,
        scope_revision=1,
        inference_revision=1,
        binding_id=None,
        scope_id=None,
        data=AnswerRefusedData(reason="no_match"),
    )
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError, match="injected issue failure"):
        await repository.finalize_answer_with_event(
            answer.answer_id,
            answer.model_copy(
                update={"status": AnswerTerminal.REFUSED, "refusal_reason": "no_match"}
            ),
            AnswerTerminal.PENDING.value,
            event,
            unanswered_issue={
                "issue_id": f"issue_{uuid.uuid4().hex}",
                "question": answer.question,
                "source": FeedbackSource.REFUSED_ANSWER,
            },
        )
    # Nothing from the failed transaction survived: not the row, not the event.
    assert (await repository.get_answer(answer.answer_id)).status == AnswerTerminal.PENDING
    assert await repository.read_events(answer.answer_id, 0, 10) == []
    assert await store.fetchone(
        "SELECT 1 FROM issues WHERE answer_id = ?", (answer.answer_id,)
    ) is None


@pytest.mark.asyncio
async def test_preloop_failure_rolls_back_when_terminal_event_insert_fails(store) -> None:
    from qa_contracts.answers import AnswerTerminal, Session, SubmitAnswer
    from qa_contracts.models import EffectiveInference, InferencePolicy, InferenceSelection
    from qa_contracts.selection import AutoSelection, HistoryPolicy
    from qa_infrastructure.repositories import SQLiteConversationRepository
    from qa_service.conversations import ConversationService

    repository = SQLiteConversationRepository(store)
    await repository.create_session(
        Session(
            session_id="s1", principal_id="p", selection=AutoSelection(),
            scope_revision=1, history_policy=HistoryPolicy.RESET_ON_SCOPE_CHANGE,
            inference=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
            inference_revision=1,
        )
    )
    accepted = await repository.accept_answer(
        "s1", SubmitAnswer(question="where"), AutoSelection(), 1,
        EffectiveInference(
            selection=InferenceSelection(policy=InferencePolicy.LOCAL_ONLY),
            profile_revision="r1", source="request",
        ), 1, "", "",
    )
    # The missing inference binding fails before generator execution. Force the
    # terminal INSERT to abort and verify the answer UPDATE rolls back with it.
    await store.execute(
        "CREATE TRIGGER reject_terminal_before_loop BEFORE INSERT ON answer_events "
        "WHEN NEW.answer_id = ? BEGIN SELECT RAISE(ABORT, 'injected'); END".replace(
            "NEW.answer_id = ?", f"NEW.answer_id = '{accepted.answer_id}'"
        )
    )
    service = ConversationService(repository=repository, qa_service=object())
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        await service.execute(accepted.answer_id)
    assert (await repository.get_answer(accepted.answer_id)).status == AnswerTerminal.PENDING
    assert await repository.read_events(accepted.answer_id, 0, 20) == []

    await store.execute("DROP TRIGGER reject_terminal_before_loop")
    terminal = await service.execute(accepted.answer_id)
    assert terminal.status == AnswerTerminal.FAILED
    assert (await repository.get_answer(accepted.answer_id)).status == AnswerTerminal.FAILED
    events = await repository.read_events(accepted.answer_id, 0, 20)
    assert [event.event for event in events] == ["answer.failed"]
    assert [event.seq for event in events] == [1]
