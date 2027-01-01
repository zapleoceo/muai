"""Облачные исполнители в Пульте: только владелец, по записи на подписку, ключ не возвращается."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console.pult_operations import OPERATIONS
from vera_shared import duet_wake
from vera_shared.db.models_console import ConsoleSecretRow
from vera_shared.office import cloud_launchers
from vera_shared.office.cloud_launchers import SECRET, Reply
from vera_shared.pult_bridge import VIA_MCP

pytestmark = pytest.mark.asyncio
PATH = "/console/api/cloud-pickup"
FORM = {"name": "Claude 2", "kind": "claude", "address": "trig_CLOUD", "token": "test-cloud-routine-token"}


@pytest.fixture(autouse=True)
def server(monkeypatch):
    monkeypatch.setenv("PULT_MCP_KEY", "ab" * 32)
    monkeypatch.setenv("CONSOLE_BASE_URL", "http://testserver")


async def test_owner_only_no_cross_origin_or_bridge(sqlite_db):
    writes = (PATH, PATH + "/check", PATH + "/remove")
    async with client(console_app(), signed_in=False) as c:
        assert (await c.get(PATH)).status_code == 401
        assert [(await c.post(path, json=FORM)).status_code for path in writes] == [401] * 3
    async with client(console_app()) as c:
        for path in writes:
            assert (await c.post(path, json=FORM, headers={"origin": "https://evil.example"})).status_code == 403
        mark = VIA_MCP.set(True)
        try:
            assert (await c.get(PATH)).status_code == 403
            assert (await c.post(PATH, json=FORM)).status_code == 403
        finally:
            VIA_MCP.reset(mark)
    assert not any("cloud-pickup" in op for op in OPERATIONS)


async def test_records_are_added_replaced_checked_and_removed(sqlite_db, monkeypatch, caplog):
    monkeypatch.setenv("DUET_WAKE_ROUTINE", "claude-duet|trig_DUET|duet-token")
    fire = AsyncMock(side_effect=[Reply(200), Reply(401)])
    monkeypatch.setattr(cloud_launchers, "fire", fire)
    async with client(console_app()) as c:
        assert (await c.get(PATH)).json() == {"launchers": [], "kinds": {"claude": "Claude", "codex": "Codex"}}
        saved = await c.post(PATH, json=FORM)
        await c.post(PATH, json={**FORM, "name": "Claude 3"})
        again = await c.post(PATH, json={**FORM, "address": "trig_NEW"})
        assert [item["name"] for item in again.json()["launchers"]] == ["Claude 3", "Claude 2"]
        checked = await c.post(PATH + "/check", json={"name": "Claude 2"})
        assert checked.json() == {"ok": True}
        assert (await c.post(PATH + "/check", json={"name": "Claude 2"})).status_code == 422
        assert (await c.post(PATH + "/check", json={"name": "нет такой"})).status_code == 409
        async with sqlite_db() as s:
            sealed = (await s.get(ConsoleSecretRow, SECRET)).value_enc
        left = await c.post(PATH + "/remove", json={"name": "Claude 2"})
        assert [item["name"] for item in left.json()["launchers"]] == ["Claude 3"]
    launcher, text = fire.await_args_list[0].args
    assert (launcher.address, text) == ("trig_NEW", "проверка")
    assert sealed.startswith("enc1:") and FORM["token"] not in sealed
    assert (await duet_wake.current_setting()).target.routine == "trig_DUET"
    assert FORM["token"] not in saved.text + again.text + checked.text + caplog.text


@pytest.mark.parametrize("change", [
    {"token": {"private": "do-not-echo"}}, {"kind": "codex"}, {"kind": "gemini"}, {"kind": ["claude"]},
    {"name": "<b>"}, {"name": ""}, {"address": "https://evil.example/fire"},
    {"kind": "codex", "address": "https://evil.example/v1/agent/cloud-launches"},
])
async def test_wrong_fields_are_refused_and_never_echoed(sqlite_db, change):
    async with client(console_app()) as c:
        refused = await c.post(PATH, json={**FORM, **change})
        assert (await c.get(PATH)).json()["launchers"] == []
    assert refused.status_code == 422
    assert "do-not-echo" not in refused.text and FORM["token"] not in refused.text
