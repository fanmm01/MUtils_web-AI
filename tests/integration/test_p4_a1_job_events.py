"""A1 regression: a long job event stream must not hide its terminal event.

A real pull emits hundreds of progress events. The JSON replay used to return
only the first 200 rows, so a client could see ``outcome_unknown``/``completed``
on the job row while the event list stopped at progress and looked unfinished.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from qa_contracts.operations import JobCommand, JobEvent, JobKind
from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import Settings


def test_job_event_replay_includes_a_terminal_event_after_many_progress_rows(
    tmp_path: Path,
) -> None:
    database = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(database).migrate("head"))
    app = create_app(Settings(mode="operational", data_dir=tmp_path / "var"))
    with TestClient(app) as client:
        assert client.get("/v1/kbs").status_code == 200
        jobs = app.state.container.jobs
        assert jobs is not None

        async def seed() -> str:
            job = await jobs.enqueue(
                JobCommand(kind=JobKind.IMPORT, payload={"kind": "import"}), "many-events"
            )
            for index in range(205):
                event = "job.completed" if index == 204 else "job.progress"
                await jobs.append_event(
                    job.job_id,
                    JobEvent(job_id=job.job_id, seq=1, event=event, progress=index / 205),
                )
            return job.job_id

        job_id = asyncio.run(seed())
        replayed = client.get(f"/v1/jobs/{job_id}/events")
        assert replayed.status_code == 200, replayed.text
        events = replayed.json()
        assert len(events) == 205, len(events)
        assert events[-1]["event"] == "job.completed"
        # Resuming after a cursor still returns the remaining tail.
        tail = client.get(
            f"/v1/jobs/{job_id}/events", headers={"Last-Event-ID": "200"}
        ).json()
        assert [item["event"] for item in tail][-1] == "job.completed"
        assert len(tail) == 5
        # SSE must page through the same full stream, not stop at the first 200.
        streamed = client.get(
            f"/v1/jobs/{job_id}/events",
            headers={"Accept": "text/event-stream"},
        ).text
        assert streamed.count("event: job.progress") == 204
        assert "event: job.completed" in streamed


def test_job_events_do_not_duplicate_rows_after_the_page_boundary(tmp_path: Path) -> None:
    """Exactly 200 + k rows: a naive paginator can repeat the boundary row."""
    database = tmp_path / "var" / "qa.sqlite3"
    asyncio.run(SQLiteStore(database).migrate("head"))
    app = create_app(Settings(mode="operational", data_dir=tmp_path / "var"))
    with TestClient(app) as client:
        assert client.get("/v1/kbs").status_code == 200
        jobs = app.state.container.jobs
        assert jobs is not None

        async def seed() -> str:
            job = await jobs.enqueue(
                JobCommand(kind=JobKind.IMPORT, payload={"kind": "import"}), "boundary"
            )
            for _ in range(201):
                await jobs.append_event(
                    job.job_id,
                    JobEvent(job_id=job.job_id, seq=1, event="job.progress", progress=0.5),
                )
            return job.job_id

        job_id = asyncio.run(seed())
        events = client.get(f"/v1/jobs/{job_id}/events").json()
        assert [item["id"] for item in events] == list(range(1, 202))
