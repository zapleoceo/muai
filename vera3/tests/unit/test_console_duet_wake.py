"""Будильник Duet в пульте: только владелец, ключ зашифрован и не утекает, одна проверка — один вызов."""
from __future__ import annotations

import json
import logging

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import duet_wake_setup
from dashboard.console.pult_operations import OPERATIONS
from sqlalchemy import select
from vera_shared import duet_wake
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleSecretRow
from vera_shared.pult_bridge import VIA_MCP

pytestmark = pytest.mark.asyncio
PATH = "/console/api/duet-wake"
TOKEN = "".join(('sk-ant-o', 'at01-012', '3456789a', 'bcdefABC', 'DEF'))
URL = "https://api.anthropic.com/v1/claude_code/routines/trig_01ABC/fire"
FORM = {"address": URL, "token": TOKEN}


@pytest.fixture(autouse=True)
def calls(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    monkeypatch.setenv("PULT_MCP_KEY", "ab" * 32)
    monkeypatch.setenv("CONSOLE_BASE_URL", "http://testserver")
    monkeypatch.delenv("DUET_WAKE_ROUTINE", raising=False)
    return []


def answer(monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request],
           reply: int | Exception = 200) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(reply, json={"error": "private-upstream-text"})

    async def fire(target: duet_wake.WakeTarget, text: str) -> int:
        async with real(transport=httpx.MockTransport(handle)) as http:
            return (await http.post(duet_wake.FIRE_URL.format(routine=target.routine),
                                    json={"text": text},
                                    headers={"Authorization": f"Bearer {target.token}"})).status_code

    real = httpx.AsyncClient
    monkeypatch.setattr(duet_wake, "fire", fire)


async def stored() -> list[ConsoleSecretRow]:
    async with get_session() as s:
        return list((await s.execute(select(ConsoleSecretRow))).scalars())


async def test_only_the_owner_from_the_console_page(sqlite_db, monkeypatch, calls):
    answer(monkeypatch, calls)
    evil = {"origin": "https://evil.example"}
    async with client(console_app(), signed_in=False) as c:
        assert [(await c.get(PATH)).status_code, (await c.post(PATH, json=FORM)).status_code,
                (await c.post(PATH + "/check")).status_code] == [401, 401, 401]
    async with client(console_app()) as c:
        assert (await c.post(PATH, json=FORM, headers=evil)).status_code == 403
        assert (await c.post(PATH + "/check", headers=evil)).status_code == 403
    assert not calls and not await stored()


async def test_agents_cannot_reach_it_through_the_pult_bridge(sqlite_db):
    assert not any("duet-wake" in operation for operation in OPERATIONS)
    mark = VIA_MCP.set(True)
    try:
        async with client(console_app()) as c:
            assert (await c.get(PATH)).status_code == 403
            assert (await c.post(PATH, json=FORM)).status_code == 403
    finally:
        VIA_MCP.reset(mark)
    assert not await stored()


async def test_saved_key_is_encrypted_never_returned_and_used_by_the_check(
        sqlite_db, monkeypatch, caplog, calls):
    caplog.set_level(logging.DEBUG)
    answer(monkeypatch, calls)
    async with client(console_app()) as c:
        assert (await c.get(PATH)).json() == {"connected": False, "source": None, "saved_at": None}
        saved = await c.post(PATH, json={"address": f" {URL}\n", "token": f" {TOKEN} "})
        status = await c.get(PATH)
        checked = await c.post(PATH + "/check")
    assert saved.status_code == 200 and saved.json() == status.json()
    assert status.json()["source"] == "console" and status.json()["saved_at"]
    assert checked.json() == {"ok": True}
    [row] = await stored()
    assert row.value_enc.startswith("enc1:")
    [call] = calls
    assert str(call.url) == URL and json.loads(call.content) == {"text": "проверка"}
    assert call.headers["authorization"] == f"Bearer {TOKEN}"
    for text in (saved.text, status.text, checked.text, caplog.text, row.value_enc):
        assert TOKEN not in text


async def test_a_new_value_replaces_the_old_one_and_the_server_one(sqlite_db, monkeypatch):
    monkeypatch.setenv("DUET_WAKE_ROUTINE", "claude-duet|trig_ENV|server-token")
    async with client(console_app()) as c:
        assert (await c.get(PATH)).json()["source"] == "server"
        await c.post(PATH, json=FORM)
        await c.post(PATH, json={"address": "trig_02DEF", "token": TOKEN + "2"})
    setting = await duet_wake.current_setting()
    assert setting is not None
    assert setting.target == duet_wake.WakeTarget("claude-duet", "trig_02DEF", TOKEN + "2")


@pytest.mark.parametrize(("change", "code"), [
    ({"address": "https://evil.example/v1/claude_code/routines/trig_01ABC/fire"}, "address"),
    ({"address": "http://api.anthropic.com/v1/claude_code/routines/trig_01ABC/fire"}, "address"),
    ({"address": None}, "address"), ({"token": "a|b with spaces and more text"}, "token"),
    ({"token": 5}, "token")])
async def test_wrong_input_is_refused_without_echo(sqlite_db, change, code):
    async with client(console_app()) as c:
        refused = await c.post(PATH, json={**FORM, **change})
    assert refused.status_code == 422
    assert refused.json() == {"detail": duet_wake_setup.REFUSALS[code][1]}
    assert not await stored()


async def test_without_the_server_key_nothing_is_saved(sqlite_db, monkeypatch):
    monkeypatch.delenv("PULT_MCP_KEY")
    async with client(console_app()) as c:
        assert (await c.post(PATH, json=FORM)).status_code == 503
    assert not await stored()


@pytest.mark.parametrize(("reply", "code"), [
    (401, "denied"), (404, "missing"), (429, "limit"), (500, "failed"),
    (httpx.ReadTimeout("slow"), "unknown")])
async def test_a_failed_check_is_one_call_and_a_plain_phrase(
        sqlite_db, monkeypatch, caplog, calls, reply, code):
    answer(monkeypatch, calls, reply)
    async with client(console_app()) as c:
        await c.post(PATH, json=FORM)
        refused = await c.post(PATH + "/check")
    status, phrase = duet_wake_setup.REFUSALS[code]
    assert refused.status_code == status and refused.json() == {"detail": phrase}
    assert len(calls) == 1 and TOKEN not in caplog.text and "private-upstream" not in caplog.text


async def test_check_without_a_saved_value_calls_nothing(sqlite_db, monkeypatch, calls):
    answer(monkeypatch, calls)
    async with client(console_app()) as c:
        assert (await c.post(PATH + "/check")).status_code == 409
    assert not calls
