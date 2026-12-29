"""Background worker entry point (A1 owner).

The worker consumes persisted jobs (import, model install, model verification):
claim → execute → persist events and the resulting state. It refuses to start
when no migrated database exists rather than pretending to consume a queue.
"""

from __future__ import annotations

import argparse
import asyncio
import signal
import threading
import uuid

from qa_contracts.base import utc_now
from qa_contracts.errors import APIError, Conflict, ProviderUnavailable
from qa_contracts.operations import JobFileDiagnostic, JobKind, JobState

from .container import Container, build_container, close_container
from .settings import load_settings

SUPPORTED_KINDS: tuple[JobKind, ...] = (
    JobKind.IMPORT,
    JobKind.MODEL_INSTALL,
    JobKind.MODEL_VERIFY,
)

LEASE_SECONDS = 120


async def run_once(container: Container, *, worker_id: str | None = None) -> str | None:
    """Claim and execute at most one job. Returns the job id, if any."""
    from datetime import UTC, datetime, timedelta

    from qa_contracts.operations import JobEvent

    from .business import services

    if not container.opened:
        if container.store is None or not container.store.database_path.exists():
            raise SystemExit(
                "qa-worker: database is not initialized; run 'qa-migrate' first"
            )
        from .container import open_container

        await open_container(container)
    bundle = await services(container)
    jobs = container.jobs
    assert jobs is not None
    await jobs.recover(datetime.now(UTC))
    # Converge installs left unknown by a dead worker: if the runtime catalog
    # now has the model, the transfer did finish. Absence proves nothing, so
    # those stay unknown until an operator explicitly resumes them.
    await _reconcile_unknown_installs(bundle, jobs)
    lease_until = datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS)
    assigned_worker = worker_id or uuid.uuid4().hex
    job = await jobs.claim(JobKind.IMPORT.value, assigned_worker, lease_until)
    if job is None:
        job = await jobs.claim(JobKind.MODEL_INSTALL.value, assigned_worker, lease_until)
    if job is None:
        job = await jobs.claim(JobKind.MODEL_VERIFY.value, assigned_worker, lease_until)
    if job is None:
        return None
    await jobs.append_event(
        job.job_id, JobEvent(job_id=job.job_id, seq=1, event="job.progress", progress=0.0)
    )

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(LEASE_SECONDS / 3)
            renewed = await jobs.renew_lease(
                job.job_id,
                assigned_worker,
                datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS),
            )
            if not renewed:
                return

    heartbeat_task = asyncio.create_task(heartbeat())

    async def cancelled() -> bool:
        current = await jobs.get(job.job_id)
        return (
            current.state != JobState.RUNNING
            or current.worker_id != assigned_worker
            or current.lease_until is None
            or current.lease_until <= datetime.now(UTC)
        )

    try:
        return await _execute_claimed_job(bundle, jobs, job, cancelled)
    finally:
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass


async def _reconcile_unknown_installs(bundle, jobs) -> None:
    from qa_contracts.models import TransferHandle
    from qa_contracts.operations import JobEventV2

    models = bundle.models
    if models is None:
        return
    for job in await jobs.list_state(JobKind.MODEL_INSTALL.value, JobState.OUTCOME_UNKNOWN):
        payload = await jobs.payload(job.job_id)
        handle = TransferHandle(
            handle_id=str(payload.get("handle_id", "")),
            target_id=str(payload.get("target_id", "")),
            model_ref=str(payload.get("model_ref", "")),
        )
        try:
            state = await models.reconcile_install(handle)
        except Exception:
            continue
        if state.phase != "completed" or state.outcome_unknown:
            continue
        # Presence in the catalog is not enough: the recovered bytes must still
        # match the identity the operator confirmed. A restored job that finds a
        # same-named tag with another digest must not become ``succeeded``.
        try:
            observed = await models.inspect_model(handle.model_ref, handle.target_id)
        except Exception:
            continue
        drift = await _install_identity_drift(models, payload, observed)
        if drift is not None:
            try:
                await jobs.update_with_event(
                    job.model_copy(
                        update={
                            "state": JobState.FAILED,
                            "progress": 1.0,
                            "error_code": "MODEL_CHANGED",
                            "worker_id": None,
                            "lease_until": None,
                        }
                    ),
                    job.revision,
                    JobEventV2(
                        job_id=job.job_id,
                        seq=1,
                        event="job.failed",
                        progress=1.0,
                        diagnostic=drift,
                    ),
                    worker_id=job.worker_id,
                )
            except Conflict:
                continue
            continue
        try:
            await jobs.update_with_event(
                job.model_copy(
                    update={
                        "state": JobState.SUCCEEDED,
                        "progress": 1.0,
                        "error_code": None,
                    }
                ),
                job.revision,
                JobEventV2(
                    job_id=job.job_id,
                    seq=1,
                    event="job.completed",
                    progress=1.0,
                    diagnostic="reconciled on worker start: the model is present",
                ),
            )
        except Conflict:
            continue


async def _execute_claimed_job(bundle, jobs, job, cancelled) -> str:
    if job.kind == JobKind.MODEL_INSTALL:
        return await _execute_model_install(bundle, jobs, job, cancelled)
    if job.kind == JobKind.MODEL_VERIFY:
        return await _execute_model_verify(bundle, jobs, job)
    payload = await jobs.payload(job.job_id)
    files: dict[str, object] = {}
    source_id = str(payload.get("source_id", ""))
    try:
        source = await bundle.sources.get(source_id)
        files = bundle.imports.file_paths(source, _manifest(payload))
    except APIError:
        files = {}
    try:
        outcome = await bundle.imports.execute(  # type: ignore[arg-type]
            job, files=files, should_cancel=cancelled
        )
    except APIError as error:
        current = await jobs.get(job.job_id)
        if current.worker_id != job.worker_id or current.state not in (
            JobState.RUNNING, JobState.CANCEL_REQUESTED
        ):
            # A recovered/reclaimed job belongs to another worker. Never let
            # this stale execution write its terminal state or event.
            return job.job_id
        if current.state == JobState.CANCEL_REQUESTED:
            return await _confirm_cancel(jobs, job)
        return await _finish(
            jobs, job, JobState.FAILED,
            error_code=error.code.value,
            event="job.failed",
            diagnostic=error.message,
        )
    if outcome.cancelled:
        current = await jobs.get(job.job_id)
        if current.worker_id != job.worker_id or current.state != JobState.CANCEL_REQUESTED:
            return job.job_id
        return await _confirm_cancel(jobs, job)
    if outcome.failed:
        return await _finish(
            jobs, job, JobState.FAILED,
            error_code="IMPORT_FAILED",
            diagnostics=outcome.diagnostics,
            event="job.failed",
            diagnostic=outcome.reason or "import produced no content",
        )
    snapshot = outcome.snapshot
    assert snapshot is not None
    # Plan §3.2.1: a confirmed import is expected to become searchable, so the
    # worker publishes its READY snapshot with compare-and-swap unless the
    # operator explicitly staged it. The build is not instantaneous, so a
    # cancel can arrive *after* ``outcome.cancelled`` was checked: re-check the
    # job state right before the pointer swap, otherwise the operator sees
    # "cancelled, nothing activated" while the new version is already live
    # (review N5).
    if not bool(payload.get("stage", False)):
        try:
            # The final ownership check, the pointer swap and the terminal
            # write share one transaction: a cancel either lands before it (no
            # publish) or after it (the job reports the version it activated).
            published = await _publish_and_finish(
                bundle, jobs, job, snapshot, outcome.diagnostics
            )
        except _PublishCancelled as stop:
            # The cancel was recorded inside the same transaction before the
            # pointer moved, so "nothing was activated" is true unless the
            # exception itself carries a version that did get activated.
            return await _confirm_cancel(
                jobs, job, published_version_id=getattr(stop, "published", None)
            )
        except APIError as error:
            # Re-check lease ownership before touching the job row: if another
            # worker reclaimed this job after lease expiry, exit silently
            # instead of calling ``_confirm_cancel`` (which raises Conflict) or
            # failing the new worker's execution.
            current = await jobs.get(job.job_id)
            if current.worker_id != job.worker_id or current.state not in (
                JobState.RUNNING,
                JobState.CANCEL_REQUESTED,
            ):
                return job.job_id
            if current.state == JobState.CANCEL_REQUESTED:
                return await _confirm_cancel(jobs, job)
            if current.lease_until is not None and current.lease_until <= utc_now():
                return job.job_id
            # A publish CAS conflict (or any domain refusal) means the pointer
            # did NOT move. Falling through would report `succeeded` with a
            # version that never became active (review path D).
            outcome.diagnostics.append(
                JobFileDiagnostic(
                    relative_path="snapshot",
                    status="skipped",
                    message=f"built but not published: {error.message}",
                )
            )
            return await _finish(
                jobs, job, JobState.FAILED,
                error_code=error.code.value,
                diagnostics=outcome.diagnostics,
                event="job.failed",
                diagnostic=error.message,
            )
        except Exception as error:
            # The transaction rolled back the publish and the terminal write.
            # Never fall through to a plain ``succeeded`` path that would
            # report a version that was not activated.
            import logging

            logging.getLogger("qa_service.worker").exception(
                "publish/terminal transaction failed for job %s", job.job_id
            )
            return await _finish(
                jobs, job, JobState.FAILED,
                error_code="PUBLISH_FAILED",
                diagnostics=[
                    JobFileDiagnostic(
                        relative_path="snapshot",
                        status="skipped",
                        message=f"publish transaction failed: {error}",
                    )
                ],
                event="job.failed",
                diagnostic="the snapshot was not activated",
            )
        else:
            return published.job_id
    return await _finish(
        jobs, job, JobState.SUCCEEDED,
        progress=1.0,
        result_version_id=snapshot.version_id,
        diagnostics=outcome.diagnostics,
        event="job.completed",
    )


async def _publish_and_finish(bundle, jobs, job, snapshot, diagnostics) -> object:
    """Publish the READY snapshot and finish the job under one store lock.

    The order inside the transaction is what makes the outcome honest:
    1. re-read the job; a queued/requested cancel aborts *before* the pointer
       can move, so "cancelled, nothing activated" is then literally true;
    2. swap the active pointer;
    3. write the terminal row + event as succeeded with the activated version.

    Any failure after step 2 rolls the whole transaction back (including the
    pointer), so the job never claims a version it did not activate and the
    pointer never moves for a job that reports another terminal state.
    """
    from qa_contracts.base import utc_now as _now
    from qa_contracts.errors import Conflict as StateConflict
    from qa_contracts.operations import JobEvent

    # The job row, the snapshot pointer and the terminal event live in the same
    # SQLite database; the nested transaction becomes a savepoint.
    async with _shared_transaction(bundle):
        current = await jobs.get(job.job_id)
        if current.state == JobState.CANCEL_REQUESTED:
            raise _PublishCancelled(job.job_id)
        if (
            current.state != JobState.RUNNING
            or (current.worker_id is not None and current.worker_id != job.worker_id)
            or (current.lease_until is not None and current.lease_until <= _now())
        ):
            raise StateConflict("a running job", f"state {current.state.value}")
        await _publish_built_snapshot(bundle, snapshot)
        return await jobs.update_with_event(
            current.model_copy(
                update={
                    "state": JobState.SUCCEEDED,
                    "progress": 1.0,
                    "worker_id": None,
                    "lease_until": None,
                    "result_version_id": snapshot.version_id,
                    "diagnostics": [
                        item.model_dump(mode="json") for item in diagnostics
                    ],
                }
            ),
            current.revision,
            JobEvent(
                job_id=job.job_id,
                seq=1,
                event="job.completed",
                progress=1.0,
            ),
            worker_id=job.worker_id,
        )


class _PublishCancelled(Exception):
    """A cancel was recorded before the pointer swap; nothing was activated.

    ``published`` stays ``None`` on that path. If a caller ever publishes and
    then detects the cancel, it must pass the version so the terminal state is
    an honest ``succeeded`` instead of "nothing was activated".
    """

    def __init__(self, job_id: str, published: str | None = None) -> None:
        super().__init__(job_id)
        self.job_id = job_id
        self.published = published


def _shared_transaction(bundle):
    """The store that owns both the KB pointer and the job rows.

    A worker without that store cannot make publish+terminal atomic, so it must
    fail loudly instead of silently running the two writes separately.
    """
    store = getattr(bundle, "store", None)
    if store is None:
        raise ProviderUnavailable(
            "the worker bundle has no shared store for an atomic publish"
        )
    return store.transaction()


async def _publish_built_snapshot(bundle, snapshot) -> None:
    """Activate one verified READY snapshot with the same CAS as the route."""
    publisher = bundle.publisher
    kb = await bundle.knowledge.get(snapshot.kb_id)
    await publisher.publish(snapshot.version_id, getattr(kb, "active_version_id", None))


async def _job_stopped(jobs, job) -> bool:
    """True when this worker no longer owns a running job.

    Used as the last gate before a side effect that must not happen after a
    cancel: a job in ``cancel_requested``, claimed by another worker or with an
    expired lease means the operator asked to stop and this worker must not
    publish.
    """
    current = await jobs.get(job.job_id)
    if current.state != JobState.RUNNING:
        return True
    if current.worker_id is not None and current.worker_id != job.worker_id:
        return True
    lease = current.lease_until
    return lease is not None and lease <= utc_now()


async def _execute_model_verify(bundle, jobs, job) -> str:
    """Recover a verification job left queued after the route enqueued it.

    The verify route normally performs the role checks synchronously and writes
    the terminal state itself, so this path only runs when that request died in
    between; re-running the checks is safe because verification has no write
    side effects on the model.
    """
    from qa_contracts.models import AccessScope, InferencePolicy, ModelRole

    models = bundle.models
    if models is None:
        return await _finish(
            jobs, job, JobState.FAILED, error_code="PROVIDER_UNAVAILABLE",
            event="job.failed", diagnostic="no model runtime is configured",
        )
    payload = await jobs.payload(job.job_id)
    roles = [ModelRole(role) for role in payload.get("roles", [])]
    container = getattr(bundle, "container", None)
    settings = getattr(container, "settings", None)
    allowed_policies = (
        list(settings.inference_policies)
        if settings is not None and getattr(settings, "inference_policies", None)
        else [InferencePolicy.LOCAL_ONLY, InferencePolicy.CONFIGURED]
    )
    access = AccessScope(
        principal_id="local-operator",
        can_manage_models=True,
        # Recovery respects the server's configured inference policies while
        # still relying on route-level authorization before enqueueing.
        allowed_policies=allowed_policies,
    )
    try:
        verification = await models.verify_model(
            str(payload.get("model_id", "")), roles, access
        )
    except Exception:
        return await _finish(
            jobs, job, JobState.FAILED, error_code="VERIFICATION_FAILED",
            event="job.failed", diagnostic="role verification could not run",
        )
    if verification.failed_roles:
        return await _finish(
            jobs, job, JobState.FAILED, error_code="VERIFICATION_FAILED",
            event="job.failed", diagnostic="one or more roles failed verification",
        )
    return await _finish(
        jobs, job, JobState.SUCCEEDED, progress=1.0, event="job.completed"
    )


async def _execute_model_install(bundle, jobs, job, cancelled) -> str:
    """Follow the persisted pull handle; never claim success without final identity."""
    from qa_contracts.models import TransferHandle
    from qa_contracts.operations import JobEvent

    models = bundle.models
    if models is None:
        return await _finish(
            jobs, job, JobState.FAILED, error_code="PROVIDER_UNAVAILABLE",
            event="job.failed", diagnostic="no model runtime is configured",
        )
    payload = await jobs.payload(job.job_id)
    handle = TransferHandle(
        handle_id=str(payload.get("handle_id", "")),
        target_id=str(payload.get("target_id", "")),
        model_ref=str(payload.get("model_ref", "")),
    )
    progress = 0.0
    transfer_completed = False
    try:
        async for state in models.follow(handle):
            if await cancelled():
                current = await jobs.get(job.job_id)
                if (
                    current.worker_id != job.worker_id
                    or current.state != JobState.CANCEL_REQUESTED
                ):
                    return job.job_id
                return await _cancel_install(jobs, job, models, handle)
            if state.total_bytes and state.bytes_downloaded is not None:
                progress = min(
                    0.99, state.bytes_downloaded / max(state.total_bytes, 1)
                )
            await jobs.append_event(
                job.job_id,
                JobEvent(
                    job_id=job.job_id, seq=1, event="job.progress",
                    progress=progress, phase=state.phase,
                    bytes_downloaded=state.bytes_downloaded,
                    total_bytes=state.total_bytes,
                ),
            )
            if state.phase == "completed":
                transfer_completed = True
                break
    except Exception:
        if await cancelled():
            current = await jobs.get(job.job_id)
            if (
                current.worker_id != job.worker_id
                or current.state != JobState.CANCEL_REQUESTED
            ):
                return job.job_id
            # A cancel while the stream broke still needs the runtime's answer,
            # not a failure claim that hides an in-flight transfer.
            return await _cancel_install(jobs, job, models, handle)
        return await _finish(
            jobs, job, JobState.FAILED, error_code="PROVIDER_UNAVAILABLE",
            event="job.failed", diagnostic="model transfer failed",
        )
    if not transfer_completed:
        # ``follow`` ended without the runtime's success status. A pull that
        # merely stopped streaming is not proof of a finished transfer, and a
        # pre-existing same-named tag must not make it look like one.
        return await _finish(
            jobs, job, JobState.FAILED, error_code="MODEL_UNAVAILABLE",
            event="job.failed",
            diagnostic="the runtime did not report transfer completion",
        )
    try:
        observed = await models.inspect_model(handle.model_ref, handle.target_id)
    except Exception:
        return await _finish(
            jobs, job, JobState.FAILED, error_code="MODEL_CHANGED",
            event="job.failed", diagnostic="model identity could not be confirmed after pull",
        )
    drift = await _install_identity_drift(models, payload, observed)
    if drift is not None:
        return await _finish(
            jobs, job, JobState.FAILED, error_code="MODEL_CHANGED",
            event="job.failed", diagnostic=drift,
        )
    return await _finish(
        jobs, job, JobState.SUCCEEDED, progress=1.0,
        diagnostics=[], event="job.completed",
        result_version_id=None,
    )


async def _install_identity_drift(models, payload: dict, observed: object) -> str | None:
    """Compare the post-pull identity with the preview the operator confirmed.

    Same implementation as the resume route: the two recovery entry points must
    never disagree about whether an identity is acceptable.
    """
    from .identity import install_identity_drift

    return await install_identity_drift(models, payload, observed)


async def _finish(
    jobs: object,
    job: object,
    state: JobState,
    *,
    event: str,
    diagnostic: str | None = None,
    **fields: object,
) -> str:
    """Persist a terminal state unless a concurrent cancel got there first."""
    from qa_contracts.errors import Conflict as StateConflict
    from qa_contracts.operations import JobEvent

    updated = job.model_copy(
        update={"state": state, "worker_id": None, "lease_until": None, **fields}
    )
    try:
        result = await jobs.update_with_event(
            updated,
            job.revision,
            JobEvent(
                job_id=job.job_id,
                seq=1,
                event=event,  # type: ignore[arg-type]
                progress=fields.get("progress"),  # type: ignore[arg-type]
                diagnostic=diagnostic,
            ),
            worker_id=job.worker_id,
        )
    except StateConflict:
        current = await jobs.get(job.job_id)
        if current.state == JobState.CANCEL_REQUESTED and current.worker_id == job.worker_id:
            return await _confirm_cancel(jobs, job)
        raise
    return result.job_id


async def _cancel_install(jobs: object, job: object, models: object, handle: object) -> str:
    """Ask the runtime to cancel; only *confirmed* cancellation is claimed.

    Ollama documents no verified request-level cancel, so ``outcome_unknown`` is
    the honest terminal state: partially downloaded layers may exist and the
    caller must reconcile rather than replay or assume a clean stop.
    """
    from qa_contracts.operations import JobEventV2

    current = await jobs.get(job.job_id)
    if current.state != JobState.CANCEL_REQUESTED:
        raise Conflict("cancel requested", f"state {current.state.value}")
    try:
        result = await models.cancel_install(handle)
    except Exception:
        result = None
    state = getattr(result, "state", "outcome_unknown")
    if state == "cancelled":
        return await _confirm_cancel(jobs, job)
    unknown = await jobs.update_with_event(
        current.model_copy(
            update={
                "state": JobState.OUTCOME_UNKNOWN,
                "worker_id": None,
                "lease_until": None,
            }
        ),
        current.revision,
        JobEventV2(
            job_id=job.job_id,
            seq=1,
            event="job.outcome_unknown",
            diagnostic=(
                "runtime could not confirm transfer cancellation; "
                "reconcile the model before retrying"
            ),
        ),
        worker_id=job.worker_id,
    )
    return unknown.job_id


async def _confirm_cancel(
    jobs: object, job: object, *, published_version_id: str | None = None
) -> str:
    from qa_contracts.operations import JobEvent

    current = await jobs.get(job.job_id)
    if current.state != JobState.CANCEL_REQUESTED:
        raise Conflict("cancel requested", f"state {current.state.value}")
    if published_version_id is not None:
        # The pointer already moved before the cancel was seen. Reporting
        # "cancelled, nothing activated" would contradict the active version.
        succeeded = await jobs.update_with_event(
            current.model_copy(
                update={
                    "state": JobState.SUCCEEDED,
                    "progress": 1.0,
                    "worker_id": None,
                    "lease_until": None,
                    "result_version_id": published_version_id,
                }
            ),
            current.revision,
            JobEvent(
                job_id=job.job_id,
                seq=1,
                event="job.completed",
                progress=1.0,
                diagnostic=(
                    "a cancel arrived after the snapshot was activated;"
                    f" version {published_version_id} is live"
                ),
            ),
            worker_id=job.worker_id,
        )
        return succeeded.job_id
    confirmed = await jobs.update_with_event(
        current.model_copy(
            update={"state": JobState.CANCELLED, "worker_id": None, "lease_until": None}
        ),
        current.revision,
        JobEvent(
            job_id=job.job_id,
            seq=1,
            event="job.cancelled",
            diagnostic="worker stopped at a safe point; no snapshot was activated",
        ),
        worker_id=job.worker_id,
    )
    return confirmed.job_id


def _manifest(payload: dict[str, object]):  # type: ignore[no-untyped-def]
    from qa_contracts.knowledge import SourceManifest

    return SourceManifest.model_validate(payload["manifest"])


def run_worker(container: Container, stop_signal: threading.Event) -> None:
    async def run() -> None:
        try:
            await _loop(container, stop_signal)
        finally:
            if container.model_runtime is not None:
                await container.model_runtime.close()

    asyncio.run(run())


async def _loop(container: Container, stop_signal: threading.Event) -> None:
    while not stop_signal.is_set():
        try:
            worked = await run_once(container)
        except Exception:  # noqa: BLE001 - one bad job must not kill the loop
            # ``_execute_claimed_job`` handles APIError; anything else (a
            # transport timeout in an adapter, an unexpected provider shape)
            # used to escape and exit the whole worker, leaving every later
            # job queued forever while the API process kept accepting work.
            import logging

            logging.getLogger("qa_service.worker").exception(
                "worker cycle failed; the job lease expires and it is retried"
            )
            await asyncio.sleep(1.0)
            continue
        if worked is None:
            await asyncio.sleep(1.0)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="qa-worker", description="Q&A assistant worker")
    parser.add_argument("--once", action="store_true", help="run a single poll cycle")
    args = parser.parse_args(argv)
    settings = load_settings()
    container = build_container(settings)
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    if args.once:
        async def single() -> str | None:
            try:
                return await run_once(container)
            finally:
                if container.model_runtime is not None:
                    await container.model_runtime.close()
                if container.store is not None:
                    await container.store.close()

        try:
            job_id = asyncio.run(single())
        except SystemExit as exc:
            raise SystemExit(str(exc)) from exc
        print("qa-worker: no queued import job" if job_id is None else f"qa-worker: {job_id}")
        return
    try:
        run_worker(container, stop)
    except SystemExit as exc:
        raise SystemExit(str(exc)) from exc
    finally:
        close_container(container)


if __name__ == "__main__":
    main()
