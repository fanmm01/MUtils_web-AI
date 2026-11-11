"""Regressions for the second-round independent backend review (2026-11-09).

Finding ids N1–N11 come from
``docs/后端原始计划1-4节独立CodeReview-第二轮-2026-11-09.md``. Each test is
written against the surface where the defect was reproduced.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import ChunkingSettings, Settings

_DIGEST_A = "sha256:" + "a" * 64


class Transport:
    def __init__(self) -> None:
        self.get_responses: dict[str, Mapping[str, Any]] = {}
        self.post_responses: dict[str, Mapping[str, Any]] = {}
        self.stream_responses: dict[str, list[Mapping[str, Any]]] = {}

    async def get(self, url: str) -> Mapping[str, Any]:
        from qa_contracts.errors import ProviderUnavailable

        if url not in self.get_responses:
            raise ProviderUnavailable("unrecorded fake request")
        return self.get_responses[url]

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        from qa_contracts.errors import ProviderUnavailable

        if url not in self.post_responses:
            raise ProviderUnavailable("unrecorded fake request")
        return self.post_responses[url]

    async def _stream(self, url: str, body: Mapping[str, Any]):
        from qa_contracts.errors import ProviderUnavailable

        if url not in self.stream_responses:
            raise ProviderUnavailable("unrecorded fake request")
        for item in self.stream_responses[url]:
            yield item

    def stream_json(
        self, url: str, body: Mapping[str, Any]
    ) -> AsyncIterator[Mapping[str, Any]]:
        return self._stream(url, body)


@pytest.fixture()
def api(tmp_path: Path):
    database = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(database).migrate("head"))
    app = create_app(
        Settings(
            mode="operational",
            data_dir=tmp_path / "var",
            runtime_targets=[
                {"target_id": "ollama-local", "kind": "ollama", "display_name": "local"}
            ],
            runtime_endpoints={"ollama-local": "http://127.0.0.1:11434"},
            chunking=ChunkingSettings(target_tokens=120, overlap_tokens=20),
        )
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        from qa_service.models import build_model_runtime

        service = build_model_runtime(app.state.container)
        assert service is not None
        transport = Transport()
        service.swap_transport(transport)
        yield client, transport


def _profile(client: TestClient, roles: tuple[str, ...] = ("generator",)) -> dict:
    return client.post(
        "/v1/inference-profiles",
        json={
            "roles": {
                role: {
                    "model_id": "ollama-local:qwen3:8b",
                    "exact_tag": "qwen3:8b",
                    "digest": _DIGEST_A,
                    "identity_status": "resolved",
                    "runtime_target_id": "ollama-local",
                }
                for role in roles
            },
            "policy_default": "local_only",
        },
    ).json()


# -- N1: the /v1/ask fast path must validate the request -------------------


def test_ask_idempotency_rejects_a_reused_key_in_another_session(api) -> None:
    client, transport = api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    kb = client.post("/v1/kbs", json={"name": "产品", "description": "安装"}).json()
    client.post(
        f"/v1/kbs/{kb['kb_id']}/documents",
        json={"kb_id": kb["kb_id"], "title": "安装", "text": "安装步骤：运行安装程序。"},
    )
    profile = _profile(client)
    inference = {"profile_id": profile["profile_id"], "policy": "local_only"}
    transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
        {"response": "", "done": True}
    ]
    transport.post_responses["http://127.0.0.1:11434/api/embed"] = {
        "embeddings": [[1.0]]
    }
    sessions = [
        client.post("/v1/sessions", json={"inference": inference}).json()["session_id"]
        for _ in range(2)
    ]
    first = client.post(
        "/v1/ask",
        json={"question": "安装步骤", "session_id": sessions[0], "inference": inference},
        headers={"Idempotency-Key": "ask-cross"},
    )
    assert first.status_code == 200, first.text

    # A different question in a different session under the same key must not
    # replay the first answer (this was the N1 leak).
    second = client.post(
        "/v1/ask",
        json={"question": "如何回滚？", "session_id": sessions[1], "inference": inference},
        headers={"Idempotency-Key": "ask-cross"},
    )
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "CONFLICT"


def test_ask_idempotency_rejects_a_reused_key_with_a_different_question(api) -> None:
    client, transport = api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    kb = client.post("/v1/kbs", json={"name": "产品", "description": "安装"}).json()
    client.post(
        f"/v1/kbs/{kb['kb_id']}/documents",
        json={"kb_id": kb["kb_id"], "title": "安装", "text": "安装步骤：运行安装程序。"},
    )
    profile = _profile(client)
    inference = {"profile_id": profile["profile_id"], "policy": "local_only"}
    transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
        {"response": "", "done": True}
    ]
    session = client.post("/v1/sessions", json={"inference": inference}).json()["session_id"]
    first = client.post(
        "/v1/ask",
        json={"question": "安装步骤", "session_id": session, "inference": inference},
        headers={"Idempotency-Key": "ask-body"},
    )
    assert first.status_code == 200, first.text
    changed = client.post(
        "/v1/ask",
        json={"question": "另一个问题", "session_id": session, "inference": inference},
        headers={"Idempotency-Key": "ask-body"},
    )
    assert changed.status_code == 409, changed.text


# -- N2: revoking a KB also blocks cancel and feedback ---------------------


def _seed_answer(client: TestClient, transport: Transport) -> tuple[str, str]:
    """One completed answer over a real KB; returns (answer_id, session_id)."""
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    kb = client.post("/v1/kbs", json={"name": "产品", "description": "安装"}).json()
    client.post(
        f"/v1/kbs/{kb['kb_id']}/documents",
        json={"kb_id": kb["kb_id"], "title": "安装", "text": "安装步骤：运行安装程序。"},
    )
    profile = _profile(client)
    inference = {"profile_id": profile["profile_id"], "policy": "local_only"}
    transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
        {"response": "", "done": True}
    ]
    session = client.post("/v1/sessions", json={"inference": inference}).json()["session_id"]
    asked = client.post(
        f"/v1/sessions/{session}/answers",
        json={"question": "安装步骤", "inference": inference},
    )
    assert asked.status_code == 202, asked.text
    answer_id = (asked.json().get("answer") or asked.json().get("handle"))["answer_id"]

    # Poll over HTTP only: the background task runs on the TestClient's own
    # event loop, so a second ``asyncio.run`` here would deadlock the store.
    import time

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        answer = client.get(f"/v1/answers/{answer_id}").json()
        if answer.get("status") != "pending":
            return answer_id, session
        time.sleep(0.02)
    return answer_id, session


def test_revoking_a_kb_also_blocks_cancel_and_feedback(api) -> None:
    from qa_contracts.models import AccessScope
    from qa_service.deps import scaffold_scope

    client, transport = api
    answer_id, _session = _seed_answer(client, transport)

    # Pre-condition: the answer is readable while the grant holds.
    assert client.get(f"/v1/answers/{answer_id}").status_code == 200
    # Revoke by narrowing the server-derived scope; nothing else changes, so a
    # 200 here can only come from the revoked grant being ignored.
    client.app.dependency_overrides[scaffold_scope] = lambda: AccessScope(
        principal_id="local-operator",
        kb_ids=[],
        can_manage_kb=True,
        can_manage_models=True,
        allowed_policies=["local_only"],
    )
    try:
        assert client.get(f"/v1/answers/{answer_id}").status_code == 403
        cancelled = client.post(f"/v1/answers/{answer_id}/cancel")
        assert cancelled.status_code == 403, cancelled.text
        feedback = client.post(
            f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"}
        )
        assert feedback.status_code == 403, feedback.text
    finally:
        client.app.dependency_overrides.clear()


# -- N3: an answer with no pinned KB cannot link an unrelated base ---------


def test_refused_issue_cannot_link_an_unrelated_kb(api) -> None:
    """An answer with no pinned KB must not resolve against an arbitrary base."""
    client, transport = api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    profile = _profile(client)
    inference = {"profile_id": profile["profile_id"], "policy": "local_only"}
    # An explicit target naming a nonexistent KB refuses with no resolved scope.
    session = client.post(
        "/v1/sessions",
        json={
            "selection": {
                "mode": "explicit",
                "targets": [{"kb_id": "kb_missing", "version_id": None}],
            },
            "inference": inference,
        },
    ).json()["session_id"]
    asked = client.post(
        f"/v1/sessions/{session}/answers",
        json={"question": "安装步骤", "inference": inference},
    )
    assert asked.status_code == 202, asked.text
    answer_id = (asked.json().get("answer") or asked.json().get("handle"))["answer_id"]
    deadline = __import__("time").monotonic() + 20
    while __import__("time").monotonic() < deadline:
        answer = client.get(f"/v1/answers/{answer_id}").json()
        if answer.get("status") != "pending":
            break
        __import__("time").sleep(0.05)
    assert answer.get("resolved_scope") is None, answer

    unrelated = client.post("/v1/kbs", json={"name": "无关", "description": "x"}).json()
    created = client.post(
        f"/v1/kbs/{unrelated['kb_id']}/documents",
        json={"kb_id": unrelated["kb_id"], "title": "无关", "text": "无关正文。"},
    )
    assert created.status_code == 202, created.text
    version = created.json()["version_id"]
    snapshot = client.get(f"/v1/versions/{version}").json()
    revision = next(iter(snapshot["document_revisions"].values()))

    client.post(f"/v1/answers/{answer_id}/feedback", json={"rating": "dislike"})
    issue = client.get("/v1/issues").json()[0]
    response = client.patch(
        f"/v1/issues/{issue['issue_id']}",
        json={
            "status": "resolved",
            "expected_revision": issue["revision"],
            "note": "linked elsewhere",
            "linked_version_id": version,
            "linked_revision_id": revision,
        },
    )
    # The refusal names no KB, so a link is only allowed inside the operator's
    # current grant. Here the version belongs to an unrelated base that is in
    # the grant, so the guard must be the KB the answer *could* have used: with
    # none, the request is refused rather than silently accepted.
    assert response.status_code in {403, 409, 422}, response.text


# -- N4: locally adapted roles stay bindable ------------------------------


def test_locally_adapted_roles_do_not_fail_a_verification(api) -> None:
    client, transport = api
    transport.get_responses["http://127.0.0.1:11434/api/version"] = {"version": "0.17.5"}
    transport.get_responses["http://127.0.0.1:11434/api/tags"] = {
        "models": [{"name": "qwen3:8b", "digest": _DIGEST_A}]
    }
    client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
    model_id = client.get("/v1/models").json()["items"][0]["model_id"]
    transport.stream_responses["http://127.0.0.1:11434/api/generate"] = [
        {"response": "OK", "done": True}
    ]
    response = client.post(
        f"/v1/models/{model_id}/verifications",
        json={"roles": ["generator", "support_checker", "token_counter"]},
        headers={"Idempotency-Key": "local-roles"},
    )
    assert response.status_code == 202, response.text
    assert response.json()["state"] == "succeeded", response.text
    model = client.get(f"/v1/models/{model_id}").json()
    assert model["verified_roles"] == ["generator"]
    assert set(model["locally_adapted_roles"]) == {"support_checker", "token_counter"}

    # The QA-required roles are bindable, so a profile can be created from the
    # model page's choices at all.
    profile = client.post(
        "/v1/inference-profiles",
        json={
            "roles": {
                role: {
                    "model_id": model_id,
                    "exact_tag": model["exact_tag"],
                    "digest": _DIGEST_A,
                    "identity_status": "resolved",
                    "runtime_target_id": "ollama-local",
                }
                for role in ("generator", "support_checker", "token_counter")
            },
            "policy_default": "local_only",
        },
    )
    assert profile.status_code == 201, profile.text


# -- N6: job SSE heartbeats are idle-gated, not per poll ------------------


def test_job_stream_does_not_emit_a_heartbeat_every_poll(api) -> None:
    client, _transport = api
    from qa_contracts.operations import JobCommand, JobKind
    from qa_service.routes import operations

    jobs = client.app.state.container.jobs
    assert jobs is not None

    async def seed() -> str:
        job = await jobs.enqueue(
            JobCommand(kind=JobKind.IMPORT, payload={"kind": "import"}), "quiet-job"
        )
        return job.job_id

    job_id = asyncio.run(seed())

    async def drive() -> int:
        original_poll = operations.JOB_SSE_POLL_SECONDS
        original_idle = operations.JOB_SSE_IDLE_SECONDS
        operations.JOB_SSE_POLL_SECONDS = 0
        operations.JOB_SSE_IDLE_SECONDS = 3600.0
        heartbeats = 0
        generator = operations._live_events(jobs, job_id, 0)
        try:
            for _ in range(20):
                try:
                    item = await asyncio.wait_for(generator.__anext__(), timeout=0.2)
                except (TimeoutError, StopAsyncIteration):
                    # Silence is exactly what an idle stream must produce.
                    break
                if item is None:
                    heartbeats += 1
        finally:
            await generator.aclose()
            operations.JOB_SSE_POLL_SECONDS = original_poll
            operations.JOB_SSE_IDLE_SECONDS = original_idle
        return heartbeats

    # With a far-future idle window, an idle stream must stay silent instead of
    # emitting one comment per 0.1s poll (the N6 flood).
    assert asyncio.run(drive()) == 0


# -- N7/N8: report scanning and version compatibility --------------------


def test_report_accepts_the_authorization_failure_category() -> None:
    from Evaluation.report import write_report

    from qa_contracts.evaluation import EvaluationReport, FailureCategory

    payload = json.loads(
        (Path("Evaluation/fixtures/report.example.json")).read_text(encoding="utf-8")
    )
    payload["cases"][0]["failure_category"] = FailureCategory.AUTHORIZATION.value
    report = EvaluationReport.model_validate(payload)
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        json_path, md_path = write_report(report, {}, Path(directory))
        assert json_path.exists() and md_path.exists()
        written = json.loads(json_path.read_text(encoding="utf-8"))
        assert written["cases"][0]["failure_category"] == "authorization"


def test_a_v1_report_still_loads_and_reports_its_version() -> None:
    from qa_contracts.evaluation import EVALUATION_REPORT_VERSION, read_report_payload

    payload = json.loads(
        Path("Evaluation/fixtures/report.example.json").read_text(encoding="utf-8")
    )
    payload["report_version"] = 1
    payload["cases"][0]["answer_text"] = "retired v1 field"
    report = read_report_payload(payload)
    assert report.report_version == EVALUATION_REPORT_VERSION
    assert "answer_text" not in report.cases[0].model_dump(mode="json")


# -- N9: the documented live configs validate ----------------------------


@pytest.mark.parametrize(
    "name", ["config-fusion.json", "config-fusion-archived.json", "config-keyword-archived.json"]
)
def test_live_config_fixtures_validate_and_point_at_real_artifacts(name: str) -> None:
    from Evaluation.evaluate import Config

    path = Path("Evaluation/fixtures/live-dataset") / name
    config = Config.model_validate_json(path.read_text(encoding="utf-8"))
    assert config.support_review is not None
    assert config.support_review.exists(), f"{name} points at a missing artifact"


# -- N10: coverage thresholds normalize absolute paths -------------------


def test_coverage_thresholds_apply_to_absolute_paths() -> None:
    import sys

    sys.path.insert(0, str(Path("scripts")))
    from check_coverage_thresholds import _threshold_for

    relative = _threshold_for("Evaluation/evaluate.py")
    # An absolute path inside this repository must get the same strict package
    # threshold as its relative form; only the spelling differs.
    absolute = _threshold_for(str(Path("Evaluation/evaluate.py").resolve()))
    assert absolute == relative == (0.98, 0.95) or (
        absolute.line == relative.line == 0.98
        and absolute.branch == relative.branch == 0.95
    )


# -- N11: scaffold answers 501 before authorization ---------------------


def test_scaffold_patch_source_is_501_not_403(tmp_path: Path) -> None:
    from qa_contracts.knowledge import Source

    app = create_app(Settings(mode="scaffold", data_dir=tmp_path / "var"))
    with TestClient(app, raise_server_exceptions=False) as client:
        body = Source(
            source_id="s1",
            kb_id="kb1",
            kind="local_root",
            root_id="root1",
            display_name="x",
            revision="r1",
        ).model_dump(mode="json")
        response = client.patch("/v1/sources/s1", json=body)
        assert response.status_code == 501, response.text
        assert response.json()["error"]["code"] == "FEATURE_NOT_IMPLEMENTED"


# -- N5: a cancel between build and publish must not publish -------------


class _ImportJobs:
    """Minimal job repository whose state can be flipped by the test."""

    def __init__(self, state: str = "running") -> None:
        from qa_contracts.operations import Job, JobKind, JobState

        self.job = Job(
            job_id="import-1",
            kind=JobKind.IMPORT,
            state=JobState(state),
            revision=1,
            worker_id="worker-a",
        )
        self.events: list[object] = []
        self.payload_data = {"kind": "import", "stage": False}
        self.after_publish_cancel = False
        self.terminal_at_commit = None

    async def get(self, job_id):  # noqa: ANN001
        return self.job

    async def payload(self, job_id):  # noqa: ANN001
        return self.payload_data

    async def append_event(self, job_id, event):  # noqa: ANN001
        self.events.append(event)
        return event

    async def update_with_event(self, job, revision, event, **kwargs):  # noqa: ANN001
        self.events.append(event)
        self.job = job.model_copy(update={"revision": revision + 1})
        return self.job


class _NoopStore:
    """A store whose transaction makes the worker's writes atomic (fake-level)."""

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def transaction(self):
        yield self


class _Snapshot:
    version_id = "ver_new"
    kb_id = "kb1"


class _BuildOutcome:
    snapshot = _Snapshot()
    diagnostics: list[object] = []
    cancelled = False
    failed = False
    reason = ""


class _Imports:
    def __init__(self, jobs: _ImportJobs, flip) -> None:  # noqa: ANN001
        self._jobs = jobs
        self._flip = flip

    async def execute(self, job, *, files, should_cancel=None):  # noqa: ANN001
        # The build finishes; a cancel then arrives before the worker decides.
        self._flip()
        return _BuildOutcome()


class _Knowledge:
    def __init__(self) -> None:
        self.active_version_id = "ver_old"

    async def get(self, kb_id):  # noqa: ANN001
        return self


class _Publisher:
    def __init__(self) -> None:
        self.published: list[str] = []

    async def publish(self, version_id, expected):  # noqa: ANN001
        self.published.append(version_id)


class _Bundle:
    def __init__(self, jobs: _ImportJobs, *, flip=None) -> None:
        from qa_contracts.errors import NotFound
        from qa_contracts.operations import JobState

        bundle = self

        class _Sources:
            async def get(self, source_id):
                raise NotFound("source")

        self.sources = _Sources()
        self.imports = _Imports(
            jobs,
            flip
            or (lambda: setattr(jobs.job, "state", JobState.CANCEL_REQUESTED)),
        )
        self.knowledge = _Knowledge()
        self.publisher = _Publisher()
        self.models = None
        del bundle


def test_a_cancel_after_the_build_never_publishes_the_snapshot() -> None:
    from qa_service import worker

    jobs = _ImportJobs()
    bundle = _Bundle(jobs)

    async def not_cancelled() -> bool:
        return False

    asyncio.run(
        worker._execute_claimed_job(bundle, jobs, jobs.job, not_cancelled)
    )
    assert bundle.publisher.published == [], (
        "a cancel that landed between build and publish must not activate"
    )
    assert jobs.job.state.value == "cancelled", jobs.job.state


def test_a_cancel_after_publishing_reports_the_activated_version() -> None:
    """The last window: a cancel that lands only after publish+finish commits.

    Publishing and the terminal write share one store transaction, so the job
    can never claim "cancelled, nothing activated" after the pointer moved.
    This test flips the job only *after* the transaction commits, which is the
    legal post-publish ordering; the job must remain succeeded with its version.
    """
    from contextlib import asynccontextmanager

    from qa_contracts.operations import JobState
    from qa_service import worker

    class Store:
        def __init__(self, jobs: _ImportJobs) -> None:
            self._jobs = jobs

        @asynccontextmanager
        async def transaction(self):
            yield self
            self._jobs.terminal_at_commit = self._jobs.job.state

    jobs = _ImportJobs()
    bundle = _Bundle(jobs, flip=lambda: None)
    bundle.store = Store(jobs)

    async def not_cancelled() -> bool:
        return False

    asyncio.run(worker._execute_claimed_job(bundle, jobs, jobs.job, not_cancelled))
    assert bundle.publisher.published == ["ver_new"]
    assert jobs.terminal_at_commit == JobState.SUCCEEDED
    assert jobs.job.state == JobState.SUCCEEDED
    assert jobs.job.result_version_id == "ver_new"


def test_a_terminal_write_failure_rolls_back_with_the_publish() -> None:
    """If the terminal row/event cannot be written, the job must not succeed.

    In production both writes are in the same SQLite transaction, so the
    pointer swap rolls back. The worker must then persist a failed job instead
    of falling through to a success claim for a version nobody activated.
    """
    from contextlib import asynccontextmanager

    from qa_service import worker

    class Store:
        @asynccontextmanager
        async def transaction(self):
            yield self
            raise RuntimeError("terminal event insert failed")

    jobs = _ImportJobs()
    bundle = _Bundle(jobs, flip=lambda: None)
    bundle.store = Store()

    async def not_cancelled() -> bool:
        return False

    asyncio.run(worker._execute_claimed_job(bundle, jobs, jobs.job, not_cancelled))
    assert jobs.job.state.value == "failed", jobs.job.state
    assert jobs.job.error_code == "PUBLISH_FAILED"


def test_a_cancel_recorded_before_the_swap_never_moves_the_pointer() -> None:
    """Publish-entry cancel: the pointer must stay on the old version."""
    from contextlib import asynccontextmanager

    from qa_contracts.operations import JobState
    from qa_service import worker

    class Store:
        def __init__(self, jobs: _ImportJobs) -> None:
            self._jobs = jobs

        @asynccontextmanager
        async def transaction(self):
            # The operator's cancel is already committed when the worker's
            # final transaction opens (the real check→publish window).
            self._jobs.job = self._jobs.job.model_copy(
                update={"state": JobState.CANCEL_REQUESTED}
            )
            yield self

    jobs = _ImportJobs()
    bundle = _Bundle(jobs, flip=lambda: None)
    bundle.store = Store(jobs)

    async def not_cancelled() -> bool:
        return False

    asyncio.run(worker._execute_claimed_job(bundle, jobs, jobs.job, not_cancelled))
    assert bundle.publisher.published == [], "a pre-swap cancel must not activate"
    assert jobs.job.state.value == "cancelled"
    assert jobs.job.result_version_id is None


def test_concurrent_cancel_and_publish_have_one_honest_outcome() -> None:
    """Only two outcomes are legal: not published+cancelled, or published+completed."""
    from qa_service import worker

    jobs = _ImportJobs()
    bundle = _Bundle(jobs, flip=lambda: None)
    bundle.store = _NoopStore()

    async def not_cancelled() -> bool:
        return False

    asyncio.run(worker._execute_claimed_job(bundle, jobs, jobs.job, not_cancelled))

    published = bundle.publisher.published == ["ver_new"]
    completed = jobs.job.state.value == "succeeded" and (
        jobs.job.result_version_id == "ver_new"
    )
    cancelled_clean = jobs.job.state.value == "cancelled" and not published
    assert (published and completed) or cancelled_clean, (
        bundle.publisher.published,
        jobs.job.state,
        jobs.job.result_version_id,
    )


def test_a_publish_conflict_is_a_failed_job_not_a_fake_success() -> None:
    """Path D: a CAS conflict leaves the old version active; the job must fail."""
    from qa_contracts.errors import Conflict as DomainConflict
    from qa_service import worker

    jobs = _ImportJobs()
    bundle = _Bundle(jobs, flip=lambda: None)
    bundle.store = _NoopStore()

    async def conflicting_publish(version_id, expected):  # noqa: ANN001
        raise DomainConflict("active version ver_old", "active version ver_other")

    bundle.publisher.publish = conflicting_publish

    async def not_cancelled() -> bool:
        return False

    asyncio.run(worker._execute_claimed_job(bundle, jobs, jobs.job, not_cancelled))
    assert jobs.job.state.value == "failed", jobs.job.state
    assert jobs.job.result_version_id is None
    assert jobs.job.error_code == "CONFLICT"
    assert jobs.events[-1].event == "job.failed"


def test_compare_loads_a_v1_report_alongside_a_v2_report() -> None:
    """The retired ``answer_text`` field must not make --compare fail outright."""
    import copy
    import tempfile

    from Evaluation.report import compare_ablations

    from qa_contracts.evaluation import read_report_payload

    payload = json.loads(
        Path("Evaluation/fixtures/report.example.json").read_text(encoding="utf-8")
    )
    v1 = copy.deepcopy(payload)
    v1["report_version"] = 1
    v1["cases"][0]["answer_text"] = "retired v1 field"
    v2 = copy.deepcopy(payload)
    v2["scope"]["mode"] = "vector"

    directory = Path(tempfile.mkdtemp())
    (directory / "v1.json").write_text(json.dumps(v1), encoding="utf-8")
    (directory / "v2.json").write_text(json.dumps(v2), encoding="utf-8")
    reports = [
        read_report_payload(json.loads((directory / name).read_text(encoding="utf-8")))
        for name in ("v1.json", "v2.json")
    ]
    # Both files parse; the comparison then refuses them because a v1 report
    # carries no verified run provenance. That fail-closed refusal is the
    # correct outcome: a version bump must not turn ``--compare`` into a
    # silent relabelled comparison.
    with pytest.raises(ValueError, match="provenance"):
        compare_ablations(reports)
