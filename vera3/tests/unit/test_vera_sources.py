"""Источники Веры читают список Офиса → Коннекторы: один реестр, только состояние."""
from __future__ import annotations

import pytest
from dashboard.console.studio_team import sources

pytestmark = pytest.mark.asyncio
CONNECTORS = [
    {"key": "listener", "id": "abc", "title": "Listener · Acer", "state": "connected",
     "last_seen": "2026-12-17T08:00:00+00:00", "model": "private-model"},
    {"key": "gmail", "title": "Gmail", "state": "partial", "active": 2, "usable": 1,
     "connect": "https://dashboard.invalid/sources/gmail/connect", "disconnect": True},
    {"key": "slack", "title": "Slack", "state": "expired"},
    {"key": "telegram", "title": "Telegram", "state": "new"},
    {"key": "whatsapp", "title": "WhatsApp", "state": "new"},
    {"key": "zalo_personal", "title": "Личный Zalo", "state": None},
]


async def _list():
    return [dict(row) for row in CONNECTORS]


async def test_inputs_are_the_connector_list_without_controls(monkeypatch):
    monkeypatch.setattr(sources, "connector_list", _list)
    rows = {row["key"]: row for row in await sources.inputs()}
    assert list(rows) == [row["key"] for row in CONNECTORS]
    assert rows["listener"]["connected"] and not rows["listener"]["broken"]
    assert rows["listener"]["last_seen"] == "2026-12-17T08:00:00+00:00" and rows["listener"]["id"] == "abc"
    assert rows["gmail"]["connected"] and not rows["gmail"]["broken"]
    assert rows["slack"]["broken"] and not rows["slack"]["connected"]
    assert not rows["telegram"]["connected"] and not rows["telegram"]["broken"]
    assert rows["zalo_personal"]["state"] == "unknown" and rows["zalo_personal"]["broken"]
    assert rows["gmail"]["how"].startswith("OAuth") and rows["zalo_personal"]["how"]
    assert all({"connect", "disconnect", "active", "usable", "model"}.isdisjoint(row) for row in rows.values())
    assert "dashboard.invalid" not in str(rows) and "private-model" not in str(rows)


async def test_runtime_returns_backfill_mode_and_sources(sqlite_db, monkeypatch):
    monkeypatch.setattr(sources, "connector_list", _list)
    data = await sources.runtime()
    assert data["paused"] is False and len(data["sources"]) == len(CONNECTORS)
