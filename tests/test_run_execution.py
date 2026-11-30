"""Run scheduling and live event regressions using a local stub pipeline."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from threading import Event
from typing import Any

import httpx
import pytest

from reconqa.config import settings
from reconqa.models import db
from reconqa.models.tables import Run
from reconqa.server import worker
from reconqa.server.app import create_app


@pytest.fixture
async def run_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[httpx.AsyncClient, worker.InProcessTaskRunner, str]]:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{tmp_path / 'reconqa.db'}")
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_session_factory", None)
    app = create_app()
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver/api/v1"
            ) as client:
                project = await client.post("projects", json={"name": "Run Scheduling"})
                assert project.status_code == 201, project.text
                yield client, app.state.task_runner, f"projects/{project.json()['id']}/runs"
    finally:
        if db._engine is not None:
            await db._engine.dispose()


def _complete_modules(kwargs: dict[str, Any]) -> dict[str, Any]:
    for module in kwargs["modules"]:
        kwargs["module_cb"](module, "running", {})
        kwargs["module_cb"](module, "completed", {})
    return {}


async def test_only_one_queued_request_runs_and_worker_ignores_duplicate_queue_item(
    run_api: tuple[httpx.AsyncClient, worker.InProcessTaskRunner, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, runner, create_url = run_api
    first_started, release = Event(), Event()
    calls: list[tuple[str, list[str]]] = []

    def fake_pipeline(path: Path, **kwargs: Any) -> dict[str, Any]:
        calls.append((path.name, kwargs["modules"]))
        if len(calls) == 1:
            first_started.set()
            assert release.wait(5)
        return _complete_modules(kwargs)

    monkeypatch.setattr(worker, "run_pipeline", fake_pipeline)
    try:
        blocker = await client.post(create_url, json={"modules": ["perf"]})
        assert blocker.status_code == 201
        assert await asyncio.to_thread(first_started.wait, 5)

        pending = await client.post(
            create_url, params={"auto_start": "false"}, json={"modules": ["merge"]}
        )
        assert pending.status_code == 201
        run_id = pending.json()["id"]
        run_url = f"runs/{run_id}"
        requests = ["perf", "java_gen"]
        responses = await asyncio.gather(*(
            client.post(f"{run_url}/execute-modules", json={"modules": [module]})
            for module in requests
        ))
        assert sorted(response.status_code for response in responses) == [200, 409]
        winner = requests[next(i for i, response in enumerate(responses) if response.status_code == 200)]
        assert (await client.post(f"{run_url}/start")).status_code == 409

        async with db.get_session_factory()() as session:
            run = await session.get(Run, run_id)
            assert run is not None and run.execution_id is not None
            assert run.config_snapshot["pending_modules"] == [winner]
            # Even a duplicate delivery after the legitimate item must not claim the run again.
            runner._queue.put_nowait((run_id, run.execution_id))
    finally:
        release.set()

    await asyncio.wait_for(runner._queue.join(), timeout=5)
    assert calls == [(blocker.json()["id"], ["perf"]), (run_id, [winner])]
    result = (await client.get(run_url)).json()
    assert result["status"] == "completed"
    assert {job["module"]: job["status"] for job in result["jobs"]} == {
        "merge": "pending",
        winner: "completed",
    }


async def test_sse_rerun_replays_only_current_execution_and_delivers_live_terminal_event(
    run_api: tuple[httpx.AsyncClient, worker.InProcessTaskRunner, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, runner, create_url = run_api
    rerun_started, release = Event(), Event()
    executions = 0

    def fake_pipeline(_path: Path, **kwargs: Any) -> dict[str, Any]:
        nonlocal executions
        executions += 1
        kwargs["log_cb"](f"execution {executions}")
        if executions == 2:
            rerun_started.set()
            assert release.wait(5)
        return _complete_modules(kwargs)

    def events(response: httpx.Response) -> list[dict[str, Any]]:
        assert response.status_code == 200
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]

    monkeypatch.setattr(worker, "run_pipeline", fake_pipeline)
    invalid = await client.post(create_url, json={"modules": ["unknown"]})
    assert invalid.status_code == 400
    created = await client.post(create_url, json={"modules": ["merge", "merge"]})
    assert created.status_code == 201
    assert len(created.json()["jobs"]) == 1
    await asyncio.wait_for(runner._queue.join(), timeout=5)
    run_id = created.json()["id"]
    run_url = f"runs/{run_id}"
    initial_events = events(await client.get(f"{run_url}/events"))
    assert initial_events[-1]["event"] == "run_completed"

    try:
        assert (await client.post(f"{run_url}/start")).status_code == 200
        assert await asyncio.to_thread(rerun_started.wait, 5)
        response_task = asyncio.create_task(client.get(f"{run_url}/events"))
        async with asyncio.timeout(5):
            while not runner._subscribers.get(run_id):
                await asyncio.sleep(0.001)
    finally:
        release.set()

    rerun_events = events(await asyncio.wait_for(response_task, timeout=5))
    execution_ids = {event["execution_id"] for event in rerun_events}
    assert len(execution_ids) == 1
    assert initial_events[-1]["execution_id"] not in execution_ids
    assert [event["message"] for event in rerun_events if event["event"] == "log"] == ["execution 2"]
    assert [event["event"] for event in rerun_events if event["event"].startswith("run_")] == [
        "run_queued",
        "run_started",
        "run_completed",
    ]
