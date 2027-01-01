"""PostgreSQL: миграции 090-091 — перенос KV, зеркало записи и удаления, сверка, экран в обоих режимах."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import asyncpg
import pytest
from dashboard.console.studio_team import state as st
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.inbox import attempts as inbox_attempts
from vera_shared.inbox import parity as inbox_parity
from vera_shared.ingest import insert_events
from vera_shared.pult_bridge import ACTOR, VIA_MCP
from vera_shared.timeutil import utc_naive_now

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"


def _sql(name: str, folder: str = "infra/migrations") -> str:
    # psql-команды (\set) asyncpg не понимает; остальное — тот же файл, что катится на прод.
    text = (MIGRATIONS.parents[1] / folder / name).read_text(encoding="utf8")
    return "\n".join(line for line in text.splitlines() if not line.startswith("\\"))


def _test_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    target = make_url(url)
    assert target.host in ("localhost", "127.0.0.1")
    return url


async def _events(n: int) -> list[int]:
    now = utc_naive_now()
    rows = await insert_events([
        {"source": "telegram", "source_event_id": f"i1-{k}", "account": "fixture",
         "content_text": "synthetic", "occurred_at": now, "received_at": now, "triage_status": "done",
         "triage_metadata": {"needs_action": True}, "importance": 50}
        for k in range(n)])
    return [r["event_id"] for r in rows]


@pytest.mark.asyncio
async def test_migration_mirror_and_parity(pg_schema_reset, monkeypatch):
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await conn.execute("DROP TABLE IF EXISTS inbox_attempts; DROP TABLE IF EXISTS inbox_items")
        e1, e2, e3, e4, e5 = await _events(5)
        # Документы, накопленные до миграции.
        await st.put("inbox_receipt", str(e1), {"decision": "noise", "reason": "Рассылка", "task_id": None,
                                                "at": "2026-12-01T10:00:00+00:00", "decision_ms": 900,
                                                "late": False, "reaction": "noise"})
        await st.put("inbox_job", str(e1), {"state": "decided", "at": "2026-12-01T10:00:00"})
        await st.put("inbox_job", str(e2), {"state": "queued", "at": "2026-12-01T10:00:00", "due": "x"})
        await st.put("inbox_receipt", "studio-abc", {"decision": "action", "task_id": "studio-abc",
                                                     "reason": "Прямое поручение", "fingerprint": "f"})

        await conn.execute(_sql("090_inbox_items.sql"))
        await conn.execute(_sql("091_inbox_items_mirror.sql"))
        await conn.execute(_sql("090_inbox_items.sql"))
        await conn.execute(_sql("091_inbox_items_mirror.sql"))
        await conn.execute("ALTER TABLE inbox_items ADD personal boolean")  # 124

        first = await conn.fetchrow("SELECT * FROM inbox_items WHERE source_kind='event' AND source_ref=$1",
                                    str(e1))
        assert (first["source"], first["account"]) == ("telegram", "fixture")
        assert (first["status"], first["decision"], first["reaction"], first["job_state"]) == (
            "decided", "noise", "no_action", "decided")
        assert (first["decision_ms"], first["sla_state"]) == (900, "in_time")
        assert first["decided_at"] is not None and first["decided_by"] == "kv:receipt"
        queued = await conn.fetchrow("SELECT status, kv_job FROM inbox_items WHERE source_ref=$1", str(e2))
        assert queued["status"] == "new" and "due" not in queued["kv_job"]
        studio = await conn.fetchrow("SELECT * FROM inbox_items WHERE source_ref='studio-abc'")
        assert (studio["source_kind"], studio["decided_by"], studio["kind"]) == ("system", "owner:studio", None)

        # Каждая новая запись KV зеркалится в той же транзакции: и через ORM, и сырым SQL.
        await st.put("inbox_job", str(e3), {"state": "queued", "fence": "f1", "at": "2026-12-01T10:00:00"})
        assert await conn.fetchval("SELECT status FROM inbox_items WHERE source_ref=$1", str(e3)) == "deciding"
        await st.put("inbox_receipt", str(e3), {"decision": "pending", "reason": "Передано", "task_id": None,
                                                "reaction": "media", "decision_ms": 16000, "late": True})
        row = await conn.fetchrow("SELECT status, kind, sla_state, decided_at FROM inbox_items WHERE source_ref=$1",
                                  str(e3))
        assert tuple(row) == ("deciding", "media", "late", None)
        await conn.execute("""UPDATE console_studio_items SET body = body || '{"decision":"action","task_id":"t-1",
                              "reaction":"reply"}'::jsonb WHERE kind='inbox_receipt' AND id=$1""", str(e3))
        row = await conn.fetchrow("SELECT status, reaction, task_id FROM inbox_items WHERE source_ref=$1", str(e3))
        assert tuple(row) == ("decided", "reply_needed", "t-1")
        await st.put("inbox_job", str(e4), {"state": "excluded", "at": "2026-12-01T10:00:00"})
        assert await conn.fetchval("SELECT status FROM inbox_items WHERE source_ref=$1", str(e4)) == "closed"

        clean = {"differ": 0, "missing": 0, "extra": 0}
        assert await inbox_parity.parity() == {
            "inbox_receipt": {"kv": 3, "tables": 3, "matched": 3, **clean},
            "inbox_job": {"kv": 4, "tables": 4, "matched": 4, **clean},
        }
        await _legacy_and_lifecycle(conn, e4)
        await _concurrent_attempts(int(first["id"]))

        # Пульт читает TOKEN_SECRET при импорте; в интеграционном прогоне его задаём сами.
        monkeypatch.setenv("TOKEN_SECRET", os.environ.get("TOKEN_SECRET") or "x" * 64)
        from dashboard.console.inbox import feed, live_feed

        answers, desktop = [], []
        for mode in ("kv", "tables"):
            monkeypatch.setenv("INBOX_STORE", mode)
            page = await feed.inbox("", "", "", "")
            answers.append({k: v for k, v in page.items() if k != "sources"})
            desktop.append(await live_feed.feed())
        assert answers[0] == answers[1]
        assert desktop[0] == desktop[1]
        [incoming] = [r for r in desktop[0]["items"] if r["id"] == first["id"]]
        assert incoming["outcome"] == {"label": "Действий не требуется", "actor": None,
                                       "reason": "Рассылка", "at": "2026-12-01T10:00:00Z"}

        # A real 091 mirror must also carry an explicitly dismissed ordinary reply in the same transaction.
        from dashboard.console.inbox import reply_resolution

        await st.put("inbox_receipt", str(e5), {"decision": "memory", "reason": "Ожидание",
                                                "reaction": "reply", "dispatcher_reaction": "reply_needed"})
        before = await feed.inbox("", "undecided", "", "")
        entry = next(item for item in before["items"] if item["id"] == str(e5))
        assert entry["waits"] and entry["reply_revision"]
        marker, caller = VIA_MCP.set(True), ACTOR.set("dot")
        try:
            assert await reply_resolution.dismiss(e5, entry["reply_revision"]) == {"dismissed": True}
        finally:
            ACTOR.reset(caller)
            VIA_MCP.reset(marker)
        receipt = await st.find("inbox_receipt", str(e5))
        assert receipt["dispatcher_reaction"] == "no_action" and receipt["reply_dismissal"]["by"] == "dot"
        assert await conn.fetchval("SELECT reaction FROM inbox_items WHERE source_ref=$1", str(e5)) == "no_action"
        for mode in ("kv", "tables"):
            monkeypatch.setenv("INBOX_STORE", mode)
            after = await feed.inbox("", "undecided", "", "")
            assert str(e5) not in {item["id"] for item in after["items"]}
            assert after["counts"]["undecided"] == before["counts"]["undecided"] - 1
            waiting = await feed.inbox("", "", "", "", waiting=True)
            assert str(e5) not in {item["id"] for item in waiting["items"]}
            history = await feed.inbox("", "history", "", "")
            assert next(item for item in history["items"] if item["id"] == str(e5))["mark"]["reaction"] == "no_action"
    finally:
        await conn.close()
        await close_engine()


async def _legacy_and_lifecycle(conn: asyncpg.Connection, ident: int) -> None:
    # Старые документы любой формы не откатывают запись KV и копируются как есть.
    await st.put("inbox_receipt", str(ident), {"decision": "memory", "decision_ms": "abc", "at": "never",
                                               "late": "maybe", "task_id": None, "reason": "x"})
    row = await conn.fetchrow("SELECT decision_ms, sla_state, decided_at, status FROM inbox_items "
                              "WHERE source_ref=$1", str(ident))
    assert tuple(row) == (None, None, None, "decided")
    await conn.execute("INSERT INTO console_studio_items(kind, id, body) VALUES ('inbox_job', '999999', '[1, 2]')")
    assert await conn.fetchval("SELECT kv_job FROM inbox_items WHERE source_ref='999999'") == "[1, 2]"
    # Удаление и смена ключа очищают старую копию.
    await conn.execute("DELETE FROM console_studio_items WHERE kind='inbox_job' AND id='999999'")
    assert await conn.fetchval("SELECT kv_job FROM inbox_items WHERE source_ref='999999'") is None
    await conn.execute("UPDATE console_studio_items SET id='studio-moved' WHERE kind='inbox_receipt' AND id=$1",
                       str(ident))
    old = await conn.fetchrow("SELECT kv_receipt, status FROM inbox_items WHERE source_ref=$1", str(ident))
    assert old["kv_receipt"] is None and old["status"] == "closed"
    assert await conn.fetchval("SELECT kv_receipt IS NOT NULL FROM inbox_items WHERE source_ref='studio-moved'")
    await conn.execute("UPDATE console_studio_items SET kind='inbox_note' WHERE kind='inbox_receipt' AND id='studio-moved'")
    assert await conn.fetchval("SELECT kv_receipt FROM inbox_items WHERE source_ref='studio-moved'") is None
    # Разошедшуюся копию находит сверка и чинит inbox_items_resync().
    await conn.execute("UPDATE inbox_items SET kv_receipt = NULL WHERE source_ref='studio-abc'")
    assert (await inbox_parity.parity())["inbox_receipt"]["missing"] == 1
    assert await conn.fetchval("SELECT inbox_items_resync()") == 1
    report = await inbox_parity.parity()
    assert all(report[k]["missing"] == report[k]["differ"] == report[k]["extra"] == 0 for k in report)


async def _concurrent_attempts(item_id: int) -> None:
    numbers = await asyncio.gather(*(
        inbox_attempts.add_attempt(item_id, queue="q", step=k, provider="p", model="m", ms=k, outcome="ok")
        for k in range(6)))
    assert sorted(numbers) == [1, 2, 3, 4, 5, 6]
    assert [a["n"] for a in await inbox_attempts.attempts(item_id)] == [1, 2, 3, 4, 5, 6]


@pytest.mark.asyncio
async def test_migration_092_up_tolerant_down_restores_091(pg_schema_reset):
    """092: любой порядок выката; откат возвращает функцию 091 и убирает таблицу."""
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    marked = '{"decision": "memory", "reaction": "memory", "security": {"system": "bybit", "action": "login_new_device"}}'
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await conn.execute("DROP TABLE IF EXISTS owner_actions; DROP TABLE IF EXISTS inbox_attempts; "
                           "DROP TABLE IF EXISTS inbox_items")
        await conn.execute(_sql("090_inbox_items.sql"))
        await conn.execute(_sql("091_inbox_items_mirror.sql"))
        await conn.execute("ALTER TABLE inbox_items ADD personal boolean")  # 124
        derive = "SELECT pg_get_functiondef('inbox_items_derive(bigint)'::regprocedure)"
        before = await conn.fetchval(derive)

        async def put(key, body):
            await conn.execute(
                "INSERT INTO console_studio_items (kind, id, body) VALUES ('inbox_receipt', $1, $2::jsonb) "
                "ON CONFLICT (kind, id) DO UPDATE SET body = EXCLUDED.body", key, body)

        async def state(key):
            row = await conn.fetchrow("SELECT kind, reaction, owner_action_id FROM inbox_items WHERE source_ref=$1", key)
            return None if row is None else (row["kind"], row["reaction"], row["owner_action_id"])

        e1, e2 = await _events(2)
        # До 092 (код выкатили раньше миграции): помеченный документ даёт обычные колонки, ничего не ломается.
        await put(str(e1), marked)
        assert await state(str(e1)) == ("message", "no_action", None)

        await conn.execute(_sql("092_owner_actions.sql"))
        await conn.execute(_sql("092_owner_actions.sql"))
        # Письма, помеченные до накатки, пересчитаны самой миграцией (без повторной записи документа).
        assert await state(str(e1)) == ("security", "security_alert", None)
        await put(str(e2), marked)
        assert await state(str(e2)) == ("security", "security_alert", None)
        await put("plain", '{"decision": "memory", "reaction": "memory"}')

        # Решение владельца переживает повторную запись документа.
        action = await conn.fetchval(
            "INSERT INTO owner_actions (system, account, action, source) VALUES ('bybit','a','login_new_device','owner_retro') RETURNING id")
        await conn.execute("UPDATE inbox_items SET reaction='expected', decided_by='owner:owner', owner_action_id=$1 "
                           "WHERE source_ref=$2", action, str(e1))
        await put(str(e1), marked.replace("login_new_device", "again"))
        assert await state(str(e1)) == ("security", "expected", action)

        await conn.execute(_sql("092_owner_actions_down.sql", "infra/rollback"))
        assert await conn.fetchval(derive) == before
        assert await conn.fetchval("SELECT to_regclass('public.owner_actions')") is None
        # Журнал не потерян: запись владельца лежит в сохранённой таблице.
        assert await conn.fetchval("SELECT count(*) FROM owner_actions_092_saved WHERE id=$1", action) == 1
        await put(str(e2), marked.replace("login_new_device", "x"))
        assert await state(str(e2)) == ("message", "no_action", None)
        await conn.execute(_sql("092_owner_actions_down.sql", "infra/rollback"))      # повтор отката безопасен
        await conn.execute(_sql("092_owner_actions.sql"))           # и накат после отката
        # Накат вернул журнал с прежними id и освободил сохранённую таблицу.
        assert await conn.fetchval("SELECT system FROM owner_actions WHERE id=$1", action) == "bybit"
        assert await conn.fetchval("SELECT count(*) FROM owner_actions_092_saved") == 0
        await conn.execute(_sql("092_owner_actions.sql"))           # повторный накат ничего не дублирует
        assert await conn.fetchval("SELECT count(*) FROM owner_actions") == 1
        # Нумерация продолжается за максимумом: новый id больше возвращённого.
        await conn.execute("INSERT INTO owner_actions (system, account, action, source) "
                           "VALUES ('okx','a','login_new_device','duet')")
        assert await conn.fetchval("SELECT id FROM owner_actions WHERE system='okx'") > action
        # Второй откат сохраняет обе записи и тоже обратим.
        await conn.execute(_sql("092_owner_actions_down.sql", "infra/rollback"))
        assert await conn.fetchval("SELECT count(*) FROM owner_actions_092_saved") == 2
        await conn.execute(_sql("092_owner_actions.sql"))
        assert await conn.fetchval("SELECT count(*) FROM owner_actions") == 2
        assert await conn.fetchval("SELECT count(*) FROM pg_indexes WHERE tablename='owner_actions' "
                                   "AND indexname='ix_owner_actions_match'") == 1
    finally:
        await conn.close()
        await close_engine()
