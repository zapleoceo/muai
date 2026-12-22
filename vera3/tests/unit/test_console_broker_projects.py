"""Verify that project operations use the scoped owner API and safe methods."""
from __future__ import annotations

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import broker_management

pytestmark = pytest.mark.asyncio
BASE = "/console/api/studio/broker"


async def test_project_management_owner_only_same_origin_and_fixed_routes(sqlite_db, monkeypatch):
    seen: list[tuple[str, str]] = []

    def broker(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"id": 3})

    def upstream() -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="https://aib.invalid", transport=httpx.MockTransport(broker))

    monkeypatch.setattr(broker_management, "_client", upstream)
    app = console_app()
    async with client(app, signed_in=False) as guest:
        assert (await guest.get(BASE + "/projects/3/detail")).status_code == 401
    async with client(app) as owner:
        bad_origin = {"origin": "https://other.invalid"}
        assert (await owner.post(BASE + "/projects/3/rotate", json={}, headers=bad_origin)).status_code == 403
        assert not seen
        assert (await owner.get(BASE + "/project-options")).status_code == 200
        assert (await owner.get(BASE + "/projects/3/detail")).status_code == 200
        for action in ("create", "3/edit", "3/agent", "3/rotate", "3/delete"):
            assert (await owner.post(f"{BASE}/projects/{action}", json={})).status_code == 200
    assert seen == [
        ("GET", "/management/project-options"), ("GET", "/management/projects/3"),
        ("POST", "/management/projects"), ("PATCH", "/management/projects/3"),
        ("PUT", "/management/projects/3/agent"), ("POST", "/management/projects/3/rotate-token"),
        ("DELETE", "/management/projects/3"),
    ]
