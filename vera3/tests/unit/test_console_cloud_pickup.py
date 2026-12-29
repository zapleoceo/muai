"""Owner-only cloud setup is separate from Duet and does not echo the key."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console.pult_operations import OPERATIONS
from vera_shared import duet_wake
from vera_shared.db.models_console import ConsoleSecretRow
from vera_shared.office.cloud_pickup_repo import SECRET
from vera_shared.pult_bridge import VIA_MCP

pytestmark = pytest.mark.asyncio
PATH = "/console/api/cloud-pickup"
FORM = {"address": "trig_CLOUD", "token": "test-cloud-routine-token"}


async def test_owner_only_no_cross_origin_or_bridge(sqlite_db):
    async with client(console_app(), signed_in=False) as c:
        assert (await c.get(PATH)).status_code == 401
        assert (await c.post(PATH, json=FORM)).status_code == 401
        assert (await c.post(PATH + "/check")).status_code == 401
    async with client(console_app()) as c:
        for path in (PATH, PATH + "/check"):
            assert (await c.post(path, json=FORM, headers={"origin": "https://evil.example"})).status_code == 403
        mark = VIA_MCP.set(True)
        try:
            assert (await c.get(PATH)).status_code == 403
            assert (await c.post(PATH, json=FORM)).status_code == 403
        finally:
            VIA_MCP.reset(mark)
    assert not any("cloud-pickup" in op for op in OPERATIONS)


async def test_separate_encrypted_setting_and_no_duet_fallback(sqlite_db, monkeypatch, caplog):
    monkeypatch.setenv("PULT_MCP_KEY", "ab" * 32)
    monkeypatch.setenv("CONSOLE_BASE_URL", "http://testserver")
    monkeypatch.setenv("DUET_WAKE_ROUTINE", "claude-duet|trig_DUET|duet-token")
    fire = AsyncMock(return_value=200)
    monkeypatch.setattr(duet_wake, "fire", fire)
    async with client(console_app()) as c:
        assert (await c.get(PATH)).json()["connected"] is False
        saved = await c.post(PATH, json=FORM)
        assert saved.status_code == 200 and saved.json()["connected"]
        checked = await c.post(PATH + "/check")
        assert checked.json() == {"ok": True}
    target, text = fire.await_args.args
    assert target.agent == "claude-cloud"
    assert target.routine == "trig_CLOUD" and text == "проверка"
    async with sqlite_db() as s:
        row = await s.get(ConsoleSecretRow, SECRET)
        assert row.value_enc.startswith("enc1:")
        assert FORM["token"] not in row.value_enc
    assert (await duet_wake.current_setting()).target.routine == "trig_DUET"
    assert FORM["token"] not in saved.text + checked.text + caplog.text


async def test_invalid_key_never_echoed(sqlite_db, monkeypatch):
    monkeypatch.setenv("CONSOLE_BASE_URL", "http://testserver")
    async with client(console_app()) as c:
        refused = await c.post(PATH, json={**FORM, "token": {"private": "do-not-echo"}})
    assert refused.status_code == 422 and "do-not-echo" not in refused.text
