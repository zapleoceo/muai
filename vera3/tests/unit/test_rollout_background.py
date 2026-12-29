"""Bridge HTTP lifespans do not start a second set of background workers."""
from __future__ import annotations

import importlib
import runpy
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest


def legacy_bridge(service, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "infra"))
    rollout = importlib.import_module("rollout")
    monkeypatch.setattr(runpy, "run_module", lambda *a, **kw: None)
    exec(rollout.BRIDGE_COMMANDS[service], {})


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["normal", "flag", "legacy"])
async def test_mcp_keeps_http_ready_without_duplicate_background_loops(monkeypatch, mode):
    from vera_mcp import server

    calls = []

    @asynccontextmanager
    async def background():
        calls.append("started")
        yield
        calls.append("stopped")

    bridge = mode != "normal"
    monkeypatch.setenv("VERA_ROLLOUT_BRIDGE", "1" if mode == "flag" else "0")
    for name in ("delivery_running", "cloud_pickup_running", "review_running"):
        monkeypatch.setattr(server, name, background)
    if mode == "legacy":
        legacy_bridge("mcp", monkeypatch)
    app = server.build_app()
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        assert (await client.get("/healthz")).status_code == 200
        assert calls == ([] if bridge else ["started"] * 3)
    assert calls == ([] if bridge else ["started"] * 3 + ["stopped"] * 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_hub_bridge_still_serves_health_without_health_worker(monkeypatch, legacy):
    from vera_hub import app as hub

    monkeypatch.setenv("VERA_ROLLOUT_BRIDGE", "0" if legacy else "1")

    async def noop():
        return None

    async def forbidden(*args):
        pytest.fail("bridge started a health worker")

    monkeypatch.setattr(hub, "init_engine", noop)
    monkeypatch.setattr(hub, "close_engine", noop)
    monkeypatch.setattr(hub, "health_loop", forbidden)
    if legacy:
        monkeypatch.setattr(hub, "build_app", hub.build_app)
        legacy_bridge("mcp-hub", monkeypatch)
    app = hub.build_app()
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        assert (await client.get("/healthz")).status_code == 200
