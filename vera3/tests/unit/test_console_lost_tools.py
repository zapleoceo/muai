"""Опрос участников групп и параметры развёртывания в пульте (раньше — `/entities/duplicates`, `/settings`)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml
from console_kit import client, console_app
from dashboard import roster_sync
from dashboard.console.vera import deploy_params
from dashboard.console.vera.gate import PREFIX

ROSTER, PARAMS = f"{PREFIX}/duplicates/roster-sync", f"{PREFIX}/deploy-params"
COMPOSE = Path(__file__).resolve().parents[2] / "infra" / "docker-compose.yml"


GOOD = {"chats": 3, "people": 40, "errors": 1, "skipped": [], "finished_at": datetime.now(UTC).isoformat()}


def _userbot(monkeypatch, answer) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    fake = SimpleNamespace(HTTPError=httpx.HTTPError, AsyncClient=lambda **_: httpx.AsyncClient(
        transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(roster_sync, "httpx", fake)
    return seen


@pytest.mark.asyncio
async def test_roster_sync_starts_once_and_hides_group_names(sqlite_db, monkeypatch):
    app = console_app()
    async with client(app) as owner, client(app, signed_in=False) as stranger:
        seen = _userbot(monkeypatch, httpx.Response(200, json={"started": True, "last": {
            **GOOD, "skipped": ["Закрытая группа"]}}))
        assert (await stranger.post(ROSTER, json={})).status_code == 401
        assert (await owner.post(ROSTER, json={}, headers={"origin": "https://other.invalid"})).status_code == 403
        assert seen == []
        reply = await owner.post(ROSTER, json={})
        assert reply.json() == {"started": True, "last": {**GOOD, "skipped": 1}}
        assert [(r.method, r.url.path) for r in seen] == [("POST", "/tools/sync_project_rosters")]
        _userbot(monkeypatch, httpx.Response(200, json={"started": False, "last": None}))
        assert (await owner.post(ROSTER, json={})).json() == {"started": False, "last": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    httpx.ConnectError("host-1.internal"), httpx.Response(401, json={}), httpx.Response(200, text="oops"),
    *(httpx.Response(200, json=body) for body in (
        [], {}, {"started": True, "running": True}, {"started": "false", "running": "false", "last": None},
        {"started": 1, "running": 0, "last": None}, {"started": None, "running": None, "last": None},
        *({"started": True, "running": True, "last": last} for last in (
            {}, "x", {**GOOD, "finished_at": None}, {**GOOD, "finished_at": "2026-12-24T01:00:00"}, {**GOOD, "people": "40"}, {**GOOD, "errors": True}, {**GOOD, "chats": -1},
            {**GOOD, "skipped": "abc"}, {**GOOD, "skipped": 2})))),
])
async def test_broken_userbot_reply_is_never_a_success(sqlite_db, monkeypatch, answer):
    _userbot(monkeypatch, answer)
    async with client(console_app()) as owner:
        start, status = await owner.post(ROSTER, json={}), await owner.get(ROSTER)
    assert (start.status_code, status.status_code) == (502, 502)
    assert "Запуск опроса не подтверждён" in start.text and "Состояние опроса неизвестно" in status.text
    assert "internal" not in start.text + status.text


@pytest.mark.asyncio
@pytest.mark.parametrize("running", [True, False])
async def test_reading_the_status_never_starts_a_sync(sqlite_db, monkeypatch, running):
    seen = _userbot(monkeypatch, httpx.Response(200, json={"running": running, "last": GOOD}))
    async with client(console_app()) as owner, client(console_app(), signed_in=False) as stranger:
        assert (await stranger.get(ROSTER)).status_code == 401
        assert (await owner.get(ROSTER)).json() == {"running": running, "last": {**GOOD, "skipped": 0}}
    assert [(r.method, r.url.path) for r in seen] == [("GET", "/tools/sync_project_rosters")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("reply", "code"), [
    ({"running": False, "last": None}, 200),
    ({"running": False, "last": {**GOOD, "finished_at": (datetime.now(UTC) - timedelta(hours=25)).isoformat()}}, 200),
    ({"running": False, "last": {"chats": 0, "people": 0}}, 502),
    (httpx.ConnectError("down"), 502),
], ids=["no-data", "stale", "partial", "source-error"])
async def test_status_without_facts_gives_no_numbers(sqlite_db, monkeypatch, reply, code):
    _userbot(monkeypatch, reply if isinstance(reply, Exception) else httpx.Response(200, json=reply))
    async with client(console_app()) as owner:
        got = await owner.get(ROSTER)
    assert got.status_code == code
    if code == 200:
        assert got.json() == {"running": False, "last": None}
    else:
        assert "неизвестно" in got.text


@pytest.mark.asyncio
async def test_deploy_params_show_only_listed_numbers(sqlite_db, monkeypatch):
    for name, _, _ in deploy_params.ENV_PARAMS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GMAIL_POLL_S", "10")
    monkeypatch.setenv("VERA_DAILY_GLOBAL_CAP_USD", "2.0")
    monkeypatch.setenv("TRIAGE_BATCH_SIZE", "not-a-number")
    monkeypatch.setattr(deploy_params, "get_settings_values", AsyncMock(
        return_value={"triage_backlog_warn": "7000", "monitor_ok_streak": "3"}))
    async with client(console_app()) as owner, client(console_app(), signed_in=False) as stranger:
        assert (await stranger.get(PARAMS)).status_code == 401
        items = (await owner.get(PARAMS)).json()
        assert (await owner.post(PARAMS, json={})).status_code == 405
    assert {i["name"]: i["value"] for i in items if i["value"] is not None} == {
        "GMAIL_POLL_S": "10", "VERA_DAILY_GLOBAL_CAP_USD": "2.0", "TRIAGE_BACKLOG_WARN": "7000"}
    assert [i["name"] for i in items] == [
        "BRAIN_TRIAGE_REPLICAS", "TRIAGE_CONCURRENCY", "TRIAGE_BATCH_SIZE", "TRIAGE_POLL_INTERVAL_S",
        "GMAIL_POLL_S", "VERA_DAILY_GLOBAL_CAP_USD", "TRIAGE_BACKLOG_WARN", "TRIAGE_BACKLOG_HUGE",
        "CLUSTER_LABEL_DEADLINE_S", "CLUSTER_LABEL_RETRIES", "MEDIA_MIN_OWN_MESSAGES", "GRAPH_HUB_PERCENTILE"]


def test_control_params_exist_in_the_settings_registry():
    from vera_shared.control import SETTINGS
    assert {name.lower() for name, _, _ in deploy_params.CONTROL_PARAMS} <= {s.key for s in SETTINGS}


def test_compose_gives_the_console_the_same_values_as_the_services():
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    shown = services["dashboard"]["environment"]
    triage = services["brain-triage"]
    for name, _, _ in deploy_params.ENV_PARAMS:
        source = (triage["deploy"]["replicas"] if name == "BRAIN_TRIAGE_REPLICAS"
                  else services["ingestor-gmail" if name == "GMAIL_POLL_S" else "brain-triage"]["environment"][name])
        assert shown[name] == source, name
