"""Сводка коннекторов: один сеанс базы за раз, свой срок у приёмников, сбой виден в журнале."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
import pytest
import pytest_asyncio
import vera_shared.db.engine as engine_mod
from dashboard.console import (
    connector_guard,
    connectors,
    connectors_repo,
    listener_devices,
    receiver_socket,
    secrets_repo,
    whatsapp,
    zalo,
    zalo_personal,
)
from dashboard.console.inbox.sources import whatsapp_signal
from dashboard.gmail_oauth_repo import list_gmail_mailboxes
from dashboard.source_registry import CATALOG
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool
from vera_shared.db.engine import get_session
from vera_shared.db.models_sources import (
    GmailAccountRow,
    SlackAuthRow,
    TelegramSessionRow,
)
from vera_shared.listener_device import KIND
from vera_shared.telegram_accounts import telegram_slots

pytestmark = pytest.mark.asyncio
PRIVATE = "fixture-private"
PHONE = "+10000000000"
LOGGER = "dashboard.console.connector_guard"


@pytest_asyncio.fixture
async def sessions(sqlite_db):
    """Считает открытые сеансы get_session. Пауза внутри даёт параллельным задачам открыть свои."""
    real = engine_mod.AsyncSessionLocal
    track = {"open": 0, "peak": 0, "total": 0}

    @asynccontextmanager
    async def counted():
        track["open"] += 1
        track["total"] += 1
        track["peak"] = max(track["peak"], track["open"])
        try:
            async with real() as db:
                await asyncio.sleep(0)
                yield db
        finally:
            track["open"] -= 1

    engine_mod.AsyncSessionLocal = counted
    yield track
    engine_mod.AsyncSessionLocal = real


async def _seed(monkeypatch) -> None:
    monkeypatch.setenv("TELEGRAM_PHONE", PHONE)
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://dashboard.invalid")
    monkeypatch.setattr(connectors, "gmail_oauth_configured", lambda: True)
    async with get_session() as s:
        s.add_all([
            GmailAccountRow(email="owner.mailbox@example.test", refresh_token_enc=PRIVATE, needs_reauth=True),
            GmailAccountRow(email="second@example.test", refresh_token_enc=PRIVATE),
            SlackAuthRow(team_id=PRIVATE, token_enc=PRIVATE, username=PRIVATE, last_error=PRIVATE, is_active=False),
            TelegramSessionRow(phone=PHONE, session_string_enc=PRIVATE),
        ])
    await listener_devices.st.put(KIND, "a" * 32, {"name": "Laptop", "model": "", "enabled": True, "after": 0,
                                                    "at": datetime.now(UTC).isoformat()})


def _receivers(monkeypatch) -> None:
    monkeypatch.setenv("WA_SOCKET", "/run/fixture-wa.sock")
    monkeypatch.setenv("ZALO_SOCKET", "/run/fixture-zalo.sock")

    async def wa(action, **body):
        return {"state": "new", "pending": 2}

    async def personal(action, **body):
        return {"state": "new"}

    monkeypatch.setattr(whatsapp, "call", wa)
    monkeypatch.setattr(zalo_personal, "call", personal)


async def _before() -> list[dict]:
    """Прежний connector_list (до PLT-18): по сеансу на источник, всё через gather. Эталон ответа."""
    async def catalog_row(source):
        key = source.key
        try:
            async with get_session() as db:
                state = await connectors_repo.catalog_summary(db, key)
            if key == "gmail":
                state["mailboxes"] = await list_gmail_mailboxes()
            if key == "telegram":
                accounts = [slot.public() for slot in await telegram_slots()]
                state["accounts"] = accounts
                if accounts:
                    state["active"] = sum(a["active"] for a in accounts)
                    state["usable"] = sum(a["state"] == "connected" for a in accounts)
                    if state["usable"]:
                        state["state"] = "partial" if state["usable"] < state["active"] else "connected"
                    else:
                        state["state"] = next((a["state"] for a in accounts if a["active"]), "inactive")
        except Exception:
            state = {"state": "unknown", "active": 0, "usable": 0}
        can_start = source.connect_url and connectors._ready(key) and state["state"] != "unknown"
        connect = (connectors.direct_login.dashboard_login_url(f"/sources/{key}/connect")
                   if connectors.direct_login.login_hosts()
                   else f"{connectors.session.dashboard_base_url()}/sources/{key}/connect")
        return {"key": key, "title": source.title, **state, "connect": connect if can_start else None,
                "disconnect": key != "telegram" and connectors.can_disconnect(key) and state["active"] > 0}

    async def wa_row():
        if whatsapp.enabled():
            return {"key": "whatsapp", "title": "WhatsApp", **await whatsapp.summary()}
        try:
            state, _, seen = await whatsapp_signal()
        except Exception:
            state, seen = "unknown", None
        return {"key": "whatsapp", "title": "WhatsApp", "state": state, "last_seen": seen}

    async def legacy():
        row = {"key": "listener", "title": "Listener", "state": "unlisted", "trusted": False}
        async with get_session() as db:
            stamp = await connectors_repo.legacy_listener_stamp(db)
        if stamp:
            row["last_received"] = stamp.replace(tzinfo=UTC).isoformat()
        return row

    async def listener_rows():
        try:
            return await listener_devices.devices() or [await legacy()]
        except Exception:
            return [{"key": "listener", "title": "Listener", "state": "unknown"}]

    catalog = [source for source in CATALOG if source.key in connectors._MODELS]
    *rows, wa, zalo_row, personal, listeners = await asyncio.gather(
        *map(catalog_row, catalog), wa_row(), zalo.zalo_summary(), zalo_personal.rows(), listener_rows())
    if personal:
        zalo_row = {**zalo_row, "personal": "separate"}
    return listeners + [*rows, wa, *personal, zalo_row]


@pytest.mark.parametrize("live", [True, False])
async def test_response_is_the_same_as_before(sqlite_db, monkeypatch, live):
    await _seed(monkeypatch)
    if live:
        _receivers(monkeypatch)
    else:
        monkeypatch.delenv("WA_SOCKET", raising=False)
        monkeypatch.delenv("ZALO_SOCKET", raising=False)
    after = await connectors.connector_list()
    assert after == await _before()
    keys = [row["key"] for row in after]
    assert keys[0] == "listener" and "whatsapp" in keys and keys[-1] == "zalo"
    assert ("zalo_personal" in keys) is live
    assert PRIVATE not in str(after)


async def test_one_database_session_at_a_time(sessions, monkeypatch):
    await _seed(monkeypatch)
    _receivers(monkeypatch)
    started = {"wa": asyncio.Event(), "zalo": asyncio.Event()}

    def meet(mine, other, reply):
        async def call(action, **body):
            # Приёмники ждут друг друга: при последовательном опросе первый не дождётся второго.
            started[mine].set()
            await asyncio.wait_for(started[other].wait(), 1)
            return reply
        return call

    monkeypatch.setattr(whatsapp, "call", meet("wa", "zalo", {"state": "new"}))
    monkeypatch.setattr(zalo_personal, "call", meet("zalo", "wa", {"state": "new"}))
    sessions.update(open=0, peak=0, total=0)
    rows = {row["key"]: row for row in await connectors.connector_list()}
    assert sessions["total"] >= 1 and sessions["peak"] == 1
    assert rows["whatsapp"]["state"] == "new" and rows["zalo_personal"]["state"] == "new"
    assert rows["gmail"]["state"] == "partial" and rows["slack"]["state"] == "expired"
    # Прежняя реализация держала несколько сеансов разом: тест действительно это ловит.
    sessions.update(open=0, peak=0, total=0)
    await _before()
    assert sessions["peak"] > 1


async def _hang(*_args, **_kwargs):
    await asyncio.sleep(30)


async def _broken_sql(db, key):
    await db.execute(text("select * from missing_fixture_table"))


def _break(monkeypatch, case: str) -> None:
    async def fail(*_args, **_kwargs):
        raise RuntimeError(PRIVATE)

    original = connectors_repo.catalog_summary

    async def slack_only(db, key, broken=fail):
        return await (broken if key == "slack" else original)(db, key)

    match case:
        case "listener":
            monkeypatch.setattr(listener_devices, "devices", fail)
        case "gmail":
            monkeypatch.setattr(connectors, "list_gmail_mailboxes", fail)
        case "telegram":
            monkeypatch.setattr(connectors, "telegram_slots", fail)
        case "slack":
            monkeypatch.setattr(connectors_repo, "catalog_summary", slack_only)
        case "slack_sql":
            monkeypatch.setattr(connectors_repo, "catalog_summary", lambda db, key: slack_only(db, key, _broken_sql))
        case "zalo":
            monkeypatch.setattr(zalo, "zalo_summary", fail)
        case "whatsapp_stored":
            monkeypatch.setattr(connectors, "whatsapp_signal", fail)
        case "whatsapp_live":
            monkeypatch.setattr(whatsapp, "summary", fail)
        case "whatsapp_deadline":
            monkeypatch.setattr(whatsapp, "call", _hang)
        case "zalo_personal_deadline":
            monkeypatch.setattr(zalo_personal, "call", _hang)


CASES = {
    # случай: (строка, приёмники включены, ожидаемая строка, тип ошибки в журнале)
    "listener": ("listener", True, {"key": "listener", "title": "Listener", "state": "unknown"}, "RuntimeError"),
    "gmail": ("gmail", True, {"state": "unknown"}, "RuntimeError"),
    "telegram": ("telegram", True, {"state": "unknown"}, "RuntimeError"),
    "slack": ("slack", True, {"state": "unknown"}, "RuntimeError"),
    "slack_sql": ("slack", True, {"state": "unknown"}, "OperationalError"),
    "zalo": ("zalo", True, {"key": "zalo", "title": "Zalo", "state": "unknown", "personal": "separate"},
             "RuntimeError"),
    "whatsapp_stored": ("whatsapp", False, {"key": "whatsapp", "title": "WhatsApp", "state": "unknown",
                                            "last_seen": None}, "RuntimeError"),
    "whatsapp_live": ("whatsapp", True, {"key": "whatsapp", "title": "WhatsApp", "state": "unknown",
                                         "server": True}, "RuntimeError"),
    "whatsapp_deadline": ("whatsapp", True, {"key": "whatsapp", "title": "WhatsApp", "state": "unknown",
                                             "server": True}, "TimeoutError"),
    "zalo_personal_deadline": ("zalo_personal", True, {"key": "zalo_personal", "title": "Личный Zalo",
                                                       "server": True, "state": "unknown"}, "TimeoutError"),
}


@pytest.mark.parametrize("case", list(CASES))
async def test_failure_and_deadline_of_each_source(sqlite_db, monkeypatch, caplog, case):
    key, live, expected, error = CASES[case]
    await _seed(monkeypatch)
    if live:
        _receivers(monkeypatch)
    else:
        monkeypatch.delenv("WA_SOCKET", raising=False)
    monkeypatch.setattr(connector_guard, "RECEIVER_DEADLINE", 0.2)
    before = {row["key"]: row for row in await connectors.connector_list()}
    assert before[key]["state"] != "unknown"
    _break(monkeypatch, case)
    caplog.set_level(logging.WARNING, logger=LOGGER)
    started = asyncio.get_running_loop().time()
    after = {row["key"]: row for row in await connectors.connector_list()}
    assert asyncio.get_running_loop().time() - started < 5  # зависший приёмник обрезан своим сроком
    row = after[key]
    if key in connectors._MODELS:
        assert row == {"key": key, "title": before[key]["title"], "state": "unknown", "active": 0, "usable": 0,
                       "connect": None, "disconnect": False}
    else:
        assert row == expected
    assert {k: v for k, v in after.items() if k != key} == {k: v for k, v in before.items() if k != key}
    source = "zalo_personal" if key == "zalo_personal" else key
    messages = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert any(f"source={source} " in m and f"error={error} " in m for m in messages), messages
    assert PRIVATE not in caplog.text and "fixture-wa.sock" not in caplog.text
    assert "missing_fixture_table" not in caplog.text


async def test_receiver_socket_logs_code_without_body_or_path(monkeypatch, caplog):
    real = httpx.AsyncClient

    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text=PRIVATE)

    monkeypatch.setattr(receiver_socket.httpx, "AsyncClient",
                        lambda **kw: real(**{**kw, "transport": httpx.MockTransport(reply)}))
    caplog.set_level(logging.WARNING, logger=receiver_socket.__name__)
    with pytest.raises(HTTPException) as failure:
        await receiver_socket.ask("/run/fixture-wa.sock", "status", {"session": PRIVATE}, name="WhatsApp")
    assert failure.value.status_code == 503
    assert "receiver=WhatsApp action=status error=HTTPStatusError status=502" in caplog.text
    with pytest.raises(HTTPException):
        await receiver_socket.ask(None, "status", {}, name="Zalo")
    assert "receiver=Zalo action=status error=NotConfigured" in caplog.text
    assert PRIVATE not in caplog.text and "fixture-wa.sock" not in caplog.text


@asynccontextmanager
async def _busy_pool(monkeypatch, wait: float):
    """Единственное соединение пула занято другим. Отдаёт список попыток взять сеанс."""
    engine = create_async_engine(engine_mod.get_engine().url, poolclass=AsyncAdaptedQueuePool,
                                 pool_size=1, max_overflow=0, pool_timeout=wait)
    factory, tries = async_sessionmaker(engine, expire_on_commit=False), []

    def session():
        tries.append(1)
        return factory()

    try:
        async with engine.connect():
            monkeypatch.setattr(engine_mod, "AsyncSessionLocal", session)
            yield tries
    finally:
        await engine.dispose()


@pytest.mark.parametrize(("wait", "deadline"), [(0.3, 10), (30, 0.3)], ids=["refused", "deadline"])
async def test_busy_pool_costs_one_wait_for_the_whole_database_part(sqlite_db, monkeypatch, caplog, wait, deadline):
    await _seed(monkeypatch)
    _receivers(monkeypatch)
    monkeypatch.setattr(connectors, "DATABASE_DEADLINE", deadline)
    async with _busy_pool(monkeypatch, wait) as tries:
        started = asyncio.get_running_loop().time()
        rows = {row["key"]: row for row in await connectors.connector_list()}
        spent = asyncio.get_running_loop().time() - started
    assert spent < 5 and len(tries) == 1   # раньше каждое чтение ждало пул заново
    assert {key for key, row in rows.items() if row["state"] == "unknown"} == {
        "listener", "gmail", "telegram", "slack", "zalo"}
    assert rows["whatsapp"]["state"] == rows["zalo_personal"]["state"] == "new"
    assert "source=database error=TimeoutError" in caplog.text


async def test_deadline_keeps_what_was_read(sqlite_db, monkeypatch):
    await _seed(monkeypatch)
    _receivers(monkeypatch)
    monkeypatch.setattr(connectors, "DATABASE_DEADLINE", 1)
    monkeypatch.setattr(zalo, "zalo_summary", _hang)
    rows = {row["key"]: row for row in await connectors.connector_list()}
    assert rows["zalo"]["state"] == "unknown"
    assert rows["gmail"]["state"] == "partial" and rows["listener"]["state"] != "unknown"


@pytest.mark.parametrize("module", [whatsapp, zalo_personal])
async def test_unexpected_receiver_reply_is_logged(monkeypatch, caplog, module):
    """Настоящая `summary`/`rows`: приёмник ответил состоянием, которого пульт не знает."""
    _receivers(monkeypatch)

    async def strange(action, **body):
        return {"state": PRIVATE}

    monkeypatch.setattr(module, "call", strange)
    if module is whatsapp:
        assert await whatsapp.summary() == {"state": "unknown", "server": True}
    else:
        assert [row["state"] for row in await zalo_personal.rows()] == ["unknown"]
    source = "whatsapp" if module is whatsapp else "zalo_personal"
    assert f"source={source} error=ValueError" in caplog.text and PRIVATE not in caplog.text


@pytest.mark.parametrize("module", [whatsapp, zalo_personal])
async def test_refused_events_reach_the_summary_apart_from_the_delivery_error(monkeypatch, module):
    """Отказ шлюза не поднимает флаг ошибки доставки, поэтому его число обязано дойти до пульта."""
    _receivers(monkeypatch)
    reply = {"state": "connected", "linked": True, "pending": 0, "delivered": 5, "rejected": 2,
             "delivery_error": False}

    async def status(action, **body):
        return {**reply, "accounts": [{**reply, "id": "primary", "name": "Основной"}]}

    monkeypatch.setattr(module, "call", status)
    if module is whatsapp:
        row = await whatsapp.summary()
        assert row["accounts"][0]["rejected"] == 2
    else:
        [row] = await zalo_personal.rows()
    assert (row["rejected"], row["pending"], row["delivery_error"]) == (2, 0, False)
    assert module._summary({"state": "new"})["rejected"] == 0


async def test_unreadable_zalo_secret_is_logged(sqlite_db, caplog):
    async with get_session() as s:
        await s.execute(text(f"DROP TABLE {secrets_repo.ConsoleSecretRow.__tablename__}"))
    assert (await zalo.zalo_summary())["state"] == "unknown"
    assert "source=zalo error=OperationalError" in caplog.text
    assert secrets_repo.ConsoleSecretRow.__tablename__ not in caplog.text
