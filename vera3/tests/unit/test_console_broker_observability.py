"""Check the owner's Broker data routes with an isolated upstream."""
from __future__ import annotations

import httpx
import pytest
from broker_kit import upstream
from console_kit import client, console_app

pytestmark = pytest.mark.asyncio
BASE = "/console/api/studio/broker"


async def test_broker_observability_requires_owner_and_keeps_upstream_paths_fixed(sqlite_db, monkeypatch):
    seen: list[httpx.Request] = []

    def broker(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert "cookie" not in request.headers
        if request.url.path == "/management/requests.csv":
            return httpx.Response(200, text="reference\njob-4\n", headers={"content-type": "text/csv"})
        return httpx.Response(200, json={"items": []})

    upstream(monkeypatch, broker)
    app = console_app()
    async with client(app, signed_in=False) as guest:
        assert (await guest.get(BASE + "/requests")).status_code == 401
        assert (await guest.get(BASE + "/overview")).status_code == 401
    assert seen == []
    async with client(app) as owner:
        overview = await owner.get(BASE + "/overview?period=7d&unexpected=1")
        assert overview.status_code == 200 and overview.headers["cache-control"] == "no-store"
        assert str(seen.pop().url) == "https://aib.zapleo.com/management/overview?period=7d"
        filters = {"type": "job", "sort": "provider", "project_name": "Vera", "model_name": "Terra",
                   "provider_name": "codex", "latency_min": "100", "tokens_max": "300", "cost_max": "0.25"}
        listed = await owner.get(BASE + "/requests", params={**filters, "irrelevant": "ignored"})
        assert listed.json() == {"items": []}
        assert dict(seen[-1].url.params) == filters
        assert (await owner.get(BASE + "/requests/job-4")).status_code == 200
        assert seen[-1].url.path == "/management/requests/job-4"
        assert (await owner.get(BASE + "/requests/not-a-reference")).status_code == 422
        exported = await owner.get(BASE + "/requests.csv", params=filters)
        assert exported.text == "reference\njob-4\n"
        assert dict(seen[-1].url.params) == filters
        assert exported.headers["content-disposition"] == 'attachment; filename="aibroker-requests.csv"'
        assert "no-store" in exported.headers["cache-control"]
        assert (await owner.get(BASE + "/requests/queue")).status_code == 200
        assert seen[-1].url.path == "/management/requests/queue"
        for path in ("/audit", "/holds", "/settings"):
            assert (await owner.get(BASE + path)).status_code == 404


async def test_broker_observability_reports_missing_feature_scope_without_upstream_detail(sqlite_db, monkeypatch):
    upstream(monkeypatch, lambda _: httpx.Response(403, json={"detail": "private upstream detail"}))
    async with client(console_app()) as owner:
        result = await owner.get(BASE + "/requests")
    assert result.status_code == 403
    assert result.json()["detail"] == "Этот раздел ещё не подключён к Брокеру."
