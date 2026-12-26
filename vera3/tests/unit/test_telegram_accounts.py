"""Synthetic MTProto sessions. No provider access, real credentials or sending."""
from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from console_kit import BASE, client, console_app
from dashboard import auth, source_actions, source_state, telegram_login
from dashboard.console.inbox import media_source
from sqlalchemy import select
from telethon.errors import SessionPasswordNeededError
from test_inbox_dispatch import add, event
from test_tg_ingest_dedup import User, _msg
from vera_shared import telegram_accounts as accounts
from vera_shared.crypto import decrypt, encrypt
from vera_shared.db import react_context
from vera_shared.db.models import EventRow
from vera_shared.db.models_sources import TelegramSessionRow as Session
from vera_shared.telegram_react.match import incoming_from_event

pytestmark = pytest.mark.asyncio
PRIMARY = "+10000000001"
SECOND = "+10000000002"
PATH = "/console/api/connectors"
INBOX = "/console/api/inbox"
REVOKE = PATH + "/telegram/revoke"


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setenv("TELEGRAM_PHONE", PRIMARY)
    monkeypatch.setenv("TELEGRAM_API_ID", "12345")
    monkeypatch.setenv("TELEGRAM_API_HASH", "mock-api")
    monkeypatch.setenv("CONSOLE_BASE_URL", BASE)
    monkeypatch.setenv("TOKEN_SECRET", "unit-test-secret")


async def _seed(db):
    await add(db, Session(phone=PRIMARY, session_string_enc=encrypt("original")))
    await accounts.save_telegram_slot(SECOND, "new", "Запасной", "", 22, "second")
    return await accounts.telegram_slots()


async def test_confirmed_owner_login_and_replay(sqlite_db, monkeypatch):
    await add(sqlite_db, Session(phone=PRIMARY, session_string_enc=encrypt("original")))
    tg = MagicMock()
    tg.connect = AsyncMock()
    tg.send_code_request = AsyncMock(return_value=SimpleNamespace(phone_code_hash="test"))
    tg.sign_in = AsyncMock(side_effect=[SessionPasswordNeededError(None), True])
    tg.get_me = AsyncMock(return_value=SimpleNamespace(id=22))
    tg.disconnect = AsyncMock()
    monkeypatch.setattr("telethon.TelegramClient", lambda *args, **kw: tg)
    monkeypatch.setattr("telethon.sessions.StringSession.save", lambda _: "synthetic-session")
    app = console_app()
    app.include_router(source_actions.router)
    app.include_router(telegram_login.router)
    start = "/api/telegram/start"
    async with client(app) as c:
        assert (await c.get(start)).status_code == 401
        prompt = await c.get("/sources/telegram/connect/new")
        assert prompt.status_code == 200 and "Подключение Telegram" in prompt.text
        assert (await c.get("/sources/telegram/connect/unknown")).status_code == 404
        c.cookies.set(auth.COOKIE_NAME, auth.issue_session()[0])
        response = await c.get("/sources/telegram/connect/new")
        assert response.status_code == 303
        form = await c.get(response.headers["location"])
        assert "Имя аккаунта" in form.text and PRIMARY not in form.text
        data = {"slot": "new", "name": "Запасной", "phone": SECOND}
        assert (await c.post(start, data={**data, "phone": PRIMARY})).status_code == 400
        tg.send_code_request.assert_not_awaited()
        page = await c.post(start, data=data)
        assert "no-store" in page.headers["cache-control"]
        fid = re.search('name="flow_id" value="([a-f0-9]+)"', page.text)[1]
        verify = "/api/telegram/verify"
        assert "2FA" in (await c.post(verify, data={"flow_id": fid, "code": "00000"})).text
        assert len(await accounts.telegram_slots()) == 1
        response = await c.post(verify, data={"flow_id": fid, "password": "mock"})
        assert "подключён" in response.text and SECOND not in response.text
        assert (await c.post(verify, data={"flow_id": fid})).status_code == 400
        tg.disconnect.assert_awaited_once()
        first, second = await accounts.telegram_slots()
        assert first.id == "primary" and decrypt(first.encrypted) == "original"
        assert second.name == data["name"] and decrypt(second.encrypted) == "synthetic-session"
        assert data["name"] in (await c.get(start + "?slot=" + second.id)).text
        assert (await c.get(start + "?slot=missing")).status_code == 404


async def test_slot_identity_history_and_targeted_revoke(sqlite_db):
    first, second = await _seed(sqlite_db)
    await accounts.telegram_pulse(first, True)
    await accounts.telegram_pulse(second, True)
    assert not await source_state.disconnect("telegram")
    for phone, name in (("+1 (000) 000-0002", "Третий"), ("+10000000003", "запасной"),
                        ("invalid", "Третий"), ("+10000000003", "123456789")):
        with pytest.raises(ValueError):
            await accounts.check_telegram_target(phone, "new", name)
    with pytest.raises(ValueError):
        await accounts.save_telegram_slot("+10000000003", "new", "Третий", "", 22, "duplicate")
    with pytest.raises(ValueError):
        await accounts.check_telegram_target(PRIMARY, second.id, "")
    await accounts.save_telegram_slot("+10000000003", "new", "Третий", "", 33, "third")
    assert len(await accounts.telegram_slots()) == 3
    await add(sqlite_db, event(11, account="userbot"), event(12, account="tg:" + second.id,
              meta={"telegram_slot": second.id, "telegram_label": second.name}))
    payload = {"confirmed": True, "id": second.id, "revision": second.revision}
    app = console_app()
    async with client(app, signed_in=False) as c:
        assert (await c.post(REVOKE, json=payload)).status_code == 401
    async with client(app) as c:
        listing = await c.get(PATH)
        assert all(hidden not in listing.text for hidden in (PRIMARY, SECOND, "enc1:", "synthetic-session"))
        provider = next(row for row in listing.json() if row["key"] == "telegram")
        assert not provider["disconnect"] and len(provider["accounts"]) == 3
        assert provider["accounts"][0]["state"] == "connected"
        assert (await c.post(REVOKE, headers={"origin": "https://example.invalid"}, json=payload)).status_code == 403
        assert (await c.post(REVOKE, json={**payload, "confirmed": False})).status_code == 400
        assert (await c.post(REVOKE, json={**payload, "id": first.id})).status_code == 409
        assert (await c.post(PATH+"/telegram/disconnect", json={"confirmed": True, "active": 3})).status_code == 404
        assert (await c.post(REVOKE, json=payload)).json() == {"stopped": 1}
        assert await accounts.telegram_active(first) and not await accounts.telegram_active(second)
        assert (await c.get(INBOX+"?tg=primary")).status_code == 422
        assert (await c.get(INBOX+"?source=telegram&tg=invalid")).status_code == 422
        for slot, ident in ((first, 11), (second, 12)):
            page = await c.get(INBOX, params={"source": "telegram", "tg": slot.id, "decision": "history"})
            assert [(x["id"], x["account_label"]) for x in page.json()["items"]] == [(str(ident), slot.name)]
            assert SECOND not in page.text and second.revision not in page.text
            assert (await c.get(f"{INBOX}/{ident}/message")).json()["source"].endswith(slot.name)
        revision = await accounts.check_telegram_target(SECOND, second.id, "")
        with pytest.raises(ValueError):
            await accounts.save_telegram_slot(SECOND, second.id, "", revision, 42, "different")
        await accounts.save_telegram_slot(SECOND, second.id, "", revision, 22, "replacement")
        assert (await c.post(REVOKE, json=payload)).status_code == 409
        with pytest.raises(ValueError):
            await accounts.save_telegram_slot(SECOND, second.id, "", revision, 22, "late")
        one, two, three = await accounts.telegram_slots()
        assert one.revision == first.revision and three.active and two.id == second.id
        assert two.revision != second.revision and not await accounts.telegram_active(second)


async def test_status_and_recovery_are_independent(sqlite_db):
    first, second = await _seed(sqlite_db)
    await accounts.telegram_pulse(first, True)
    await accounts.telegram_pulse(second, False)
    assert [s.state for s in await accounts.telegram_slots()] == ["connected", "error"]
    await accounts.telegram_pulse(second, True)
    assert [s.state for s in await accounts.telegram_slots()] == ["connected", "connected"]
    assert await accounts.revoke_telegram_slot(second.id, second.revision)
    await accounts.telegram_pulse(second, True)
    assert [s.state for s in await accounts.telegram_slots()] == ["connected", "inactive"]


async def test_same_peer_and_message_ids_are_scoped(sqlite_db, monkeypatch):
    from ingestor_telegram import message_save as userbot

    first, second = await _seed(sqlite_db)
    for key in ("sync_message_entities", "private_proof"):
        monkeypatch.setattr(userbot, key, AsyncMock(return_value={}))
    monkeypatch.setattr(userbot, "min_own_messages", AsyncMock(return_value=1))
    tg = SimpleNamespace(get_me=AsyncMock(return_value=User(id=11)))
    peer = User(id=42, first_name="fixture", last_name=None, username=None)
    for slot in (first, second, second, first):
        await userbot.save_message(tg, _msg(123, peer, peer), slot)
    service = User(id=777000)
    await userbot.save_message(tg, _msg(890, service, service), first)
    assert await accounts.revoke_telegram_slot(second.id, second.revision)
    with pytest.raises(userbot.SessionChanged):   # не «сохранено»: сообщение остаётся в буфере
        await userbot.save_message(tg, _msg(124, peer, peer), second)
    async with sqlite_db() as db:
        rows = list(await db.scalars(select(EventRow).order_by(EventRow.id)))
        assert [r.source_event_id for r in rows] == ["tg:42:123", f"tg:{second.id}:42:123"]
        assert [r.account for r in rows] == ["userbot", f"tg:{second.id}"]
        assert rows[1].metadata_["telegram_label"] == second.name
        assert incoming_from_event(rows[1]) is None and incoming_from_event(rows[0]) is not None
        assert await react_context.source_message_id(rows[1].id) is None
        assert await react_context.chat_lines(42, rows[1].id) == []
        original = {"meta": rows[1].metadata_, "account": rows[1].account, "source_event_id": rows[1].source_event_id}
        assert media_source._peer(original)["telegram_slot"] == second.id
        with pytest.raises(media_source.Unavailable):
            media_source._peer({**original, "account": "userbot"})


async def test_live_pool_and_media_without_primary_fallback(sqlite_db, monkeypatch):
    from ingestor_telegram import avatar_backfill, tools_http
    from ingestor_telegram import telegram_receivers as userbot

    first, second = await _seed(sqlite_db)
    sockets = {}

    def make(session, *_args):
        tg = MagicMock()
        sockets[session] = tg
        tg.connect = AsyncMock()
        tg.is_user_authorized = AsyncMock(return_value=True)
        tg.get_me = AsyncMock()
        tg.disconnect = AsyncMock()
        tg.run_until_disconnected = AsyncMock(side_effect=asyncio.Event().wait)
        return tg

    monkeypatch.setattr(userbot, "StringSession", lambda s: s)
    monkeypatch.setattr(userbot, "TelegramClient", make)
    monkeypatch.setattr(avatar_backfill, "run_avatar_backfill", AsyncMock())
    monkeypatch.setattr(tools_http, "media_payload", AsyncMock(return_value={"ok": True}))
    pool = userbot.TelegramReceivers()
    try:
        await pool.reconcile([first])
        async with asyncio.timeout(8):
            while first.id not in pool.clients:
                await asyncio.sleep(0.02)
        primary = pool.tasks[first.id][1]
        await pool.reconcile([first, second])
        async with asyncio.timeout(8):
            while second.id not in pool.clients:
                await asyncio.sleep(0.02)
        assert await pool.media(second.id) is sockets["second"]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pool.route), base_url=BASE,
                                     headers={"X-Internal-Secret": "test-internal-secret"}) as c:
            payload = {"chat_id": 10, "msg_id": 5, "telegram_slot": second.id}
            assert (await c.post("/media/download", json=payload)).status_code == 200
            tools_http.media_payload.assert_awaited_once_with(sockets["second"], 10, 5)
            assert await accounts.revoke_telegram_slot(second.id, second.revision)
            assert (await c.post("/media/info", json=payload)).status_code == 410
            await pool.reconcile(await accounts.telegram_slots())
            assert primary is pool.tasks[first.id][1] and not primary.done()
            sockets["original"].disconnect.assert_not_awaited()
            sockets["second"].disconnect.assert_awaited_once()
            assert await accounts.revoke_telegram_slot(first.id, first.revision)
            assert (await c.post("/tools/list_dialogs", json={})).status_code == 503
    finally:
        await pool.reconcile([])
    assert not pool.clients and not pool.tasks
