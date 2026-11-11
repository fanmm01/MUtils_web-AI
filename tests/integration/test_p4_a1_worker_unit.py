"""A1 worker unit edges: reconcile, install/verify, and terminal CAS handling.

These call the worker's private steps with in-memory fakes so each failure path
is deterministic. The assertion is always the durable outcome: no fake success,
no lost audit, and a stale worker never writes another worker's terminal state.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from qa_contracts.errors import Conflict, ProviderUnavailable
from qa_contracts.models import ModelRole, TransferState
from qa_contracts.operations import Job, JobKind, JobState
from qa_service import worker


def _job(state: JobState = JobState.RUNNING, **updates) -> Job:
    values = {
        "job_id": "job-1",
        "kind": JobKind.MODEL_INSTALL,
        "state": state,
        "revision": 3,
        "worker_id": "worker-a",
        "lease_until": datetime.now(UTC) + timedelta(minutes=1),
    }
    values.update(updates)
    return Job(**values)


class Jobs:
    def __init__(self, job: Job, payload: dict | None = None) -> None:
        self.job = job
        self.payload_data = payload or {}
        self.events: list[object] = []
        self.conflict_once = False
        self.updated: list[tuple[Job, int]] = []

    async def get(self, job_id):
        return self.job

    async def payload(self, job_id):
        return self.payload_data

    async def list_state(self, kind, state):
        return [self.job] if self.job.state == state else []

    async def update_with_event(self, job, revision, event, **kwargs):
        if self.conflict_once:
            self.conflict_once = False
            raise Conflict("revision", "stale")
        self.updated.append((job, revision))
        self.events.append(event)
        self.job = job.model_copy(update={"revision": revision + 1})
        return self.job

    async def append_event(self, job_id, event):
        self.events.append(event)
        return event


class Models:
    def __init__(self) -> None:
        self.reconcile_result = TransferState(
            handle_id="h", phase="completed", outcome_unknown=False
        )
        self.inspect_error: Exception | None = None
        self.follow_items: list[TransferState] = []
        self.follow_error: Exception | None = None
        self.cancel_state = "outcome_unknown"
        self.verify_result: object | None = None
        self.verify_error: Exception | None = None
        self.cancelled = False

    async def reconcile_install(self, handle):
        if isinstance(self.reconcile_result, Exception):
            raise self.reconcile_result
        return self.reconcile_result

    async def inspect_model(self, model_ref, target_id=None):
        if self.inspect_error is not None:
            raise self.inspect_error
        return object()

    async def follow(self, handle):
        for item in self.follow_items:
            yield item
        if self.follow_error is not None:
            raise self.follow_error

    async def cancel_install(self, handle):
        self.cancelled = True
        return type("R", (), {"state": self.cancel_state})()

    async def verify_model(self, model_id, roles, access):
        if self.verify_error is not None:
            raise self.verify_error
        return self.verify_result


class Bundle:
    def __init__(self, models: Models | None, *, publisher=None, store=None) -> None:
        self.models = models
        self.publisher = publisher
        self.store = store


async def test_reconcile_unknown_installs_rejects_a_drifted_digest() -> None:
    """Catalog presence with the wrong digest is not the confirmed model."""
    from qa_contracts.models import InstallPreview, ModelIdentity

    class PreviewModels(Models):
        def __init__(self) -> None:
            super().__init__()
            self.preview = InstallPreview(
                preview_id="p1",
                target_id="t",
                target_location="local",
                model_ref="m",
                preview_hash="hash",
                identity_status="resolved",
                expected_identity=ModelIdentity(
                    model_id="m",
                    exact_tag="m",
                    digest="sha256:" + "a" * 64,
                    identity_status="resolved",
                    runtime_target_id="t",
                ),
                principal_id="p",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )

        async def get_preview(self, preview_id):
            return self.preview

        async def inspect_model(self, model_ref, target_id=None):
            return type(
                "Observed",
                (),
                {"digest": "sha256:" + "b" * 64, "exact_tag": model_ref},
            )()

    models = PreviewModels()
    jobs = Jobs(
        _job(JobState.OUTCOME_UNKNOWN),
        {
            "handle_id": "h",
            "target_id": "t",
            "model_ref": "m",
            "preview_id": "p1",
        },
    )
    await worker._reconcile_unknown_installs(Bundle(models), jobs)
    assert jobs.job.state == JobState.FAILED
    assert jobs.job.error_code == "MODEL_CHANGED"
    assert "preview" in (jobs.events[-1].diagnostic or "")


async def test_reconcile_unknown_installs_marks_only_confirmed_catalog_presence() -> None:
    models = Models()
    jobs = Jobs(
        _job(JobState.OUTCOME_UNKNOWN),
        {"handle_id": "h", "target_id": "t", "model_ref": "m"},
    )
    await worker._reconcile_unknown_installs(Bundle(models), jobs)
    assert jobs.job.state == JobState.SUCCEEDED
    assert jobs.job.progress == 1.0
    assert [event.event for event in jobs.events] == ["job.completed"]

    # An unknown transfer stays unknown even if reconcile returned something.
    models.reconcile_result = TransferState(
        handle_id="h", phase="pulling", outcome_unknown=True
    )
    jobs = Jobs(_job(JobState.OUTCOME_UNKNOWN), {"handle_id": "h", "target_id": "t"})
    await worker._reconcile_unknown_installs(Bundle(models), jobs)
    assert jobs.job.state == JobState.OUTCOME_UNKNOWN
    assert jobs.events == []


async def test_reconcile_unknown_installs_handles_each_failure_without_claiming() -> None:
    jobs = Jobs(_job(JobState.OUTCOME_UNKNOWN), {})
    await worker._reconcile_unknown_installs(Bundle(None), jobs)
    assert jobs.events == []

    models = Models()
    models.reconcile_result = ProviderUnavailable("down")  # type: ignore[assignment]
    jobs = Jobs(_job(JobState.OUTCOME_UNKNOWN), {"handle_id": "h", "target_id": "t"})
    await worker._reconcile_unknown_installs(Bundle(models), jobs)
    assert jobs.job.state == JobState.OUTCOME_UNKNOWN

    models = Models()
    models.inspect_error = ProviderUnavailable("catalog changed")
    jobs = Jobs(_job(JobState.OUTCOME_UNKNOWN), {"handle_id": "h", "target_id": "t"})
    await worker._reconcile_unknown_installs(Bundle(models), jobs)
    assert jobs.job.state == JobState.OUTCOME_UNKNOWN
    assert jobs.events == []

    models = Models()
    jobs = Jobs(_job(JobState.OUTCOME_UNKNOWN), {"handle_id": "h", "target_id": "t"})
    jobs.conflict_once = True
    await worker._reconcile_unknown_installs(Bundle(models), jobs)
    assert jobs.job.state == JobState.OUTCOME_UNKNOWN


async def test_install_follows_progress_and_confirms_identity() -> None:
    models = Models()
    models.follow_items = [
        TransferState(handle_id="h", phase="pulling", bytes_downloaded=5, total_bytes=10),
        TransferState(handle_id="h", phase="completed", bytes_downloaded=10, total_bytes=10),
    ]
    jobs = Jobs(_job(), {"handle_id": "h", "target_id": "t", "model_ref": "m"})
    result = await worker._execute_claimed_job(Bundle(models), jobs, jobs.job, _not_cancelled)
    assert result == "job-1"
    assert jobs.job.state == JobState.SUCCEEDED
    events = [event for event in jobs.events if event.event == "job.progress"]
    assert events and events[-1].progress == 0.99


async def test_install_fails_on_transfer_identity_and_missing_runtime() -> None:
    models = Models()
    models.follow_error = ProviderUnavailable("stream broke")
    jobs = Jobs(_job(), {"handle_id": "h", "target_id": "t", "model_ref": "m"})
    await worker._execute_claimed_job(Bundle(models), jobs, jobs.job, _not_cancelled)
    assert jobs.job.state == JobState.FAILED
    assert jobs.events[-1].event == "job.failed"

    models = Models()
    models.inspect_error = ProviderUnavailable("identity gone")
    # The identity check only runs after a transfer the runtime confirmed.
    models.follow_items = [TransferState(handle_id="h", phase="completed")]
    jobs = Jobs(_job(), {"handle_id": "h", "target_id": "t", "model_ref": "m"})
    await worker._execute_claimed_job(Bundle(models), jobs, jobs.job, _not_cancelled)
    assert jobs.job.state == JobState.FAILED
    assert jobs.job.error_code == "MODEL_CHANGED"

    jobs = Jobs(_job(), {})
    await worker._execute_claimed_job(Bundle(None), jobs, jobs.job, _not_cancelled)
    assert jobs.job.state == JobState.FAILED
    assert jobs.job.error_code == "PROVIDER_UNAVAILABLE"


async def test_install_without_a_confirmed_transfer_is_not_a_success() -> None:
    """A stream that stops without ``phase=completed`` proves nothing.

    A pre-existing same-named tag used to make this look successful: the worker
    inspected the catalog and marked the job done even though the pull never
    reported success.
    """
    models = Models()
    models.follow_items = [
        TransferState(handle_id="h", phase="pulling", bytes_downloaded=5, total_bytes=10)
    ]
    jobs = Jobs(_job(), {"handle_id": "h", "target_id": "t", "model_ref": "m"})
    await worker._execute_claimed_job(Bundle(models), jobs, jobs.job, _not_cancelled)
    assert jobs.job.state == JobState.FAILED
    assert jobs.job.error_code == "MODEL_UNAVAILABLE"
    assert "completion" in (jobs.events[-1].diagnostic or "")


async def test_install_rejects_a_digest_that_drifted_from_the_preview() -> None:
    """The confirmed preview pins bytes; a different digest is not that model."""
    from qa_contracts.models import InstallPreview, ModelIdentity

    class PreviewRepository:
        def __init__(self, preview) -> None:
            self._preview = preview

        async def get_preview(self, preview_id):
            return self._preview

    class PreviewModels(Models):
        def __init__(self, preview) -> None:
            super().__init__()
            self._previews = PreviewRepository(preview)
            self.follow_items = [TransferState(handle_id="h", phase="completed")]

        async def get_preview(self, preview_id):
            return await self._previews.get_preview(preview_id)

        async def inspect_model(self, model_ref, target_id=None):
            return type(
                "Observed", (), {"digest": "sha256:" + "d" * 64, "exact_tag": model_ref}
            )()

    from datetime import UTC, datetime, timedelta

    preview = InstallPreview(
        preview_id="p1",
        target_id="t",
        target_location="local",
        model_ref="m",
        preview_hash="hash",
        identity_status="resolved",
        expected_identity=ModelIdentity(
            model_id="m",
            exact_tag="m",
            digest="sha256:" + "a" * 64,
            identity_status="resolved",
            runtime_target_id="t",
        ),
        principal_id="p",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    jobs = Jobs(
        _job(),
        {"handle_id": "h", "target_id": "t", "model_ref": "m", "preview_id": "p1"},
    )
    await worker._execute_claimed_job(
        Bundle(PreviewModels(preview)), jobs, jobs.job, _not_cancelled
    )
    assert jobs.job.state == JobState.FAILED
    assert jobs.job.error_code == "MODEL_CHANGED"
    assert "preview" in (jobs.events[-1].diagnostic or "")


async def test_install_cancellation_is_confirmed_or_honestly_unknown() -> None:
    models = Models()
    models.follow_items = [
        TransferState(handle_id="h", phase="pulling", bytes_downloaded=1, total_bytes=10)
    ]
    jobs = Jobs(
        _job(state=JobState.CANCEL_REQUESTED),
        {"handle_id": "h", "target_id": "t", "model_ref": "m"},
    )
    models.cancel_state = "cancelled"
    await worker._execute_claimed_job(Bundle(models), jobs, jobs.job, _cancelled)
    assert models.cancelled
    assert jobs.job.state == JobState.CANCELLED

    models = Models()
    models.follow_error = ProviderUnavailable("broke while cancelling")
    models.cancel_state = "outcome_unknown"
    jobs = Jobs(
        _job(state=JobState.CANCEL_REQUESTED),
        {"handle_id": "h", "target_id": "t", "model_ref": "m"},
    )
    await worker._execute_claimed_job(Bundle(models), jobs, jobs.job, _cancelled)
    assert jobs.job.state == JobState.OUTCOME_UNKNOWN
    assert jobs.events[-1].event == "job.outcome_unknown"


async def test_verification_paths_cover_success_failure_and_missing_runtime() -> None:
    ok = type("V", (), {"failed_roles": []})()
    models = Models()
    models.verify_result = ok
    jobs = Jobs(
        _job(kind=JobKind.MODEL_VERIFY),
        {"model_id": "m", "roles": [ModelRole.GENERATOR.value]},
    )
    await worker._execute_claimed_job(Bundle(models), jobs, jobs.job, _not_cancelled)
    assert jobs.job.state == JobState.SUCCEEDED

    failed = type("V", (), {"failed_roles": [ModelRole.GENERATOR]})()
    models = Models()
    models.verify_result = failed
    jobs = Jobs(
        _job(kind=JobKind.MODEL_VERIFY),
        {"model_id": "m", "roles": [ModelRole.GENERATOR.value]},
    )
    await worker._execute_claimed_job(Bundle(models), jobs, jobs.job, _not_cancelled)
    assert jobs.job.state == JobState.FAILED
    assert jobs.job.error_code == "VERIFICATION_FAILED"

    models = Models()
    models.verify_error = RuntimeError("bad payload")
    jobs = Jobs(
        _job(kind=JobKind.MODEL_VERIFY),
        {"model_id": "m", "roles": [ModelRole.GENERATOR.value]},
    )
    await worker._execute_claimed_job(Bundle(models), jobs, jobs.job, _not_cancelled)
    assert jobs.job.state == JobState.FAILED

    jobs = Jobs(_job(kind=JobKind.MODEL_VERIFY), {})
    await worker._execute_claimed_job(Bundle(None), jobs, jobs.job, _not_cancelled)
    assert jobs.job.state == JobState.FAILED
    assert jobs.job.error_code == "PROVIDER_UNAVAILABLE"


async def test_finish_hands_a_cancelled_race_to_confirm_cancel() -> None:
    jobs = Jobs(_job(state=JobState.CANCEL_REQUESTED), {})
    conflict = Conflict("revision", "stale")
    attempts = {"finish": 0}

    async def update_with_event(job, revision, event, **kwargs):
        if event.event == "job.completed":
            attempts["finish"] += 1
            jobs.job = jobs.job.model_copy(update={"state": JobState.CANCEL_REQUESTED})
            raise conflict
        jobs.events.append(event)
        jobs.job = job.model_copy(update={"revision": revision + 1})
        return jobs.job

    jobs.update_with_event = update_with_event  # type: ignore[method-assign]
    result = await worker._finish(
        jobs, jobs.job, JobState.SUCCEEDED, event="job.completed"
    )
    assert result == "job-1"
    assert attempts["finish"] == 1
    assert [event.event for event in jobs.events] == ["job.cancelled"]


async def test_finish_propagates_a_conflict_that_is_not_a_cancel() -> None:
    jobs = Jobs(_job(), {})
    jobs.conflict_once = True
    with pytest.raises(Conflict):
        await worker._finish(jobs, jobs.job, JobState.SUCCEEDED, event="job.completed")


async def test_cancel_install_requires_a_requested_cancel() -> None:
    jobs = Jobs(_job(state=JobState.RUNNING), {})
    with pytest.raises(Conflict):
        await worker._cancel_install(jobs, jobs.job, Models(), object())


async def test_confirm_cancel_requires_a_requested_state() -> None:
    jobs = Jobs(_job(state=JobState.RUNNING), {})
    with pytest.raises(Conflict):
        await worker._confirm_cancel(jobs, jobs.job)


async def test_run_once_refuses_an_initialized_database_requirement(monkeypatch) -> None:
    from qa_service.container import build_container
    from qa_service.settings import Settings

    container = build_container(Settings(mode="operational", data_dir="/nonexistent-p4-a1"))
    with pytest.raises(SystemExit, match="not initialized"):
        await worker.run_once(container)


async def test_run_once_opens_a_migrated_database_and_claims_no_work(tmp_path) -> None:
    from qa_infrastructure.sqlite import SQLiteStore
    from qa_service.container import build_container
    from qa_service.settings import Settings

    database = tmp_path / "var" / "qa.sqlite3"
    await SQLiteStore(database).migrate("head")
    container = build_container(Settings(mode="operational", data_dir=tmp_path / "var"))
    try:
        assert await worker.run_once(container, worker_id="worker-a") is None
        assert container.opened
        assert await SQLiteStore(database).migrate("head") is not None
    finally:
        if container.store is not None:
            await container.store.close()


async def test_run_once_claims_an_import_and_heartbeats_until_done(tmp_path, monkeypatch) -> None:
    """The real claim path + heartbeat task are exercised without a runtime."""
    from qa_contracts.operations import JobCommand, JobKind
    from qa_infrastructure.repositories import SQLiteJobRepository
    from qa_infrastructure.sqlite import SQLiteStore
    from qa_service.container import build_container
    from qa_service.settings import Settings

    database = tmp_path / "var" / "qa.sqlite3"
    await SQLiteStore(database).migrate("head")
    container = build_container(Settings(mode="operational", data_dir=tmp_path / "var"))
    # run_once opens the store itself and binds repositories before services().
    seeded = SQLiteStore(database)
    await seeded.open()
    try:
        jobs = SQLiteJobRepository(seeded)
        await jobs.enqueue(
            JobCommand(
                kind=JobKind.IMPORT,
                payload={"kind": "import", "source_id": "missing"},
            ),
            "heartbeat-job",
        )
    finally:
        await seeded.close()
    monkeypatch.setattr(worker, "LEASE_SECONDS", 60)
    try:
        claimed = await worker.run_once(container, worker_id="worker-a")
        assert claimed == "heartbeat-job"
        assert container.jobs is not None
        finished = await container.jobs.get("heartbeat-job")
        assert finished.state in (JobState.SUCCEEDED, JobState.FAILED)
    finally:
        if container.store is not None:
            await container.store.close()


async def test_worker_loop_survives_a_failed_cycle_and_stop_signal(monkeypatch) -> None:
    import threading

    class Container:
        pass

    stop = threading.Event()
    calls = {"n": 0}

    async def fake_run_once(container):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transport timeout")
        stop.set()
        return None

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(worker, "run_once", fake_run_once)
    monkeypatch.setattr(worker.asyncio, "sleep", fake_sleep)
    await worker._loop(Container(), stop)
    assert calls["n"] == 2


async def _not_cancelled() -> bool:
    return False


async def _cancelled() -> bool:
    return True
