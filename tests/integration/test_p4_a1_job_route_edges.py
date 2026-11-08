"""A1 job-event route edges: cursor validation and empty replay."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from qa_contracts.operations import JobCommand, JobKind
from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.routes.operations import _cursor, _event_name
from qa_service.settings import Settings


def test_cursor_validation() -> None:
    from qa_contracts.errors import ValidationFailed

    assert _cursor(None) == 0
    assert _cursor("7") == 7
    for bad in ("x", "-1"):
        try:
            _cursor(bad)
        except ValidationFailed as error:
            assert error.details[0].field == "Last-Event-ID"
        else:
            raise AssertionError(f"{bad} must be rejected")


def test_event_name_supports_v1_and_v2() -> None:
    from qa_contracts.operations import JobEvent, JobEventV2

    assert _event_name(JobEvent(job_id="j", seq=1, event="job.completed")) == "job.completed"
    assert (
        _event_name(
            JobEventV2(
                job_id="j",
                seq=1,
                event="job.outcome_unknown",
                diagnostic="runtime could not confirm cancellation",
            )
        )
        == "job.outcome_unknown"
    )


def test_empty_job_stream_replays_as_an_empty_list(tmp_path: Path) -> None:
    database = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(database).migrate("head"))
    app = create_app(Settings(mode="operational", data_dir=tmp_path / "var"))
    with TestClient(app) as client:
        assert client.get("/v1/kbs").status_code == 200
        jobs = app.state.container.jobs
        assert jobs is not None

        async def seed() -> str:
            job = await jobs.enqueue(
                JobCommand(kind=JobKind.IMPORT, payload={"kind": "import"}), "empty-events"
            )
            return job.job_id

        job_id = asyncio.run(seed())
        assert client.get(f"/v1/jobs/{job_id}/events").json() == []
        assert client.get("/v1/jobs/missing/events").status_code == 404
        bad = client.get(
            f"/v1/jobs/{job_id}/events", headers={"Last-Event-ID": "nope"}
        )
        assert bad.status_code == 422
        negative = client.get(
            f"/v1/jobs/{job_id}/events", headers={"Last-Event-ID": "-2"}
        )
        assert negative.status_code == 422
