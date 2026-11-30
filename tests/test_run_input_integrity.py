"""Regression tests for run inputs and saved credential scope."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from reconqa.config import settings
from reconqa.models import db as db_mod
from reconqa.server.app import create_app
from reconqa.server.routers import projects


@pytest.fixture
async def client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setattr(settings, "data_dir", tmp_path / "workspaces")
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setattr(db_mod, "_engine", None)
    monkeypatch.setattr(db_mod, "_session_factory", None)
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as api,
    ):
        yield api
    await db_mod.get_engine().dispose()


async def _create_project(api: httpx.AsyncClient, name: str) -> str:
    response = await api.post("/api/v1/projects", json={"name": name})
    response.raise_for_status()
    return response.json()["id"]


async def test_run_target_and_replay_credentials_require_project_scope(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = await _create_project(client, "Current Project")
    other = await _create_project(client, "Other Project")
    target = await client.post(
        f"/api/v1/projects/{other}/targets",
        json={"root_domain": "example.test", "base_url": "https://api.example.test"},
    )
    target.raise_for_status()

    run = await client.post(
        f"/api/v1/projects/{current}/runs?auto_start=false",
        json={"target_id": target.json()["id"], "modules": ["merge"]},
    )
    assert run.status_code == 404

    credential = await client.post(
        f"/api/v1/projects/{current}/auth-profiles",
        json={"name": "QA Profile", "auth_type": "headers"},
    )
    credential.raise_for_status()
    credential_id = credential.json()["id"]

    # No request should leave the service before the current project has registered the origin.
    execute = AsyncMock()
    monkeypatch.setattr(projects, "_execute_single_replay", execute)
    for route, credential_field in [
        ("replay", {"credential_id": credential_id}),
        ("replay-matrix", {"credential_ids": [credential_id]}),
    ]:
        response = await client.post(
            f"/api/v1/projects/{current}/{route}",
            json={"url": "https://api.example.test/status", **credential_field},
        )
        assert response.status_code == 403
    execute.assert_not_called()


async def test_har_upload_keeps_same_names_in_and_across_batches(
    client: httpx.AsyncClient,
) -> None:
    project_id = await _create_project(client, "HAR Upload")
    run = await client.post(
        f"/api/v1/projects/{project_id}/runs?auto_start=false",
        json={"modules": ["merge"]},
    )
    run.raise_for_status()
    upload_url = f"/api/v1/runs/{run.json()['id']}/hars"

    def har(path: str) -> tuple[str, tuple[str, str, str]]:
        entry = {
            "request": {"method": "GET", "url": f"https://api.example.test/{path}"},
            "response": {"status": 200},
        }
        return ("files", ("recording.har", json.dumps({"log": {"entries": [entry]}}), "application/json"))

    first = await client.post(upload_url, files=[har("one"), har("two")], data={"slim": "false"})
    first.raise_for_status()
    second = await client.post(upload_url, files=[har("three")], data={"slim": "false"})
    second.raise_for_status()

    def captured_paths(response: httpx.Response) -> dict[str, str]:
        return {item["scenario"]: item["output_path"] for item in response.json()["import_result"]["hars"]}

    paths = captured_paths(first) | captured_paths(second)
    assert second.json()["total_hars"] == len(paths) == 3
    for name, path in zip(["one", "two", "three"], paths.values(), strict=True):
        entry = json.loads(Path(path).read_text())["log"]["entries"][0]
        assert entry["request"]["url"] == f"https://api.example.test/{name}"
