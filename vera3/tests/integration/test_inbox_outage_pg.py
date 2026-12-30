"""PostgreSQL: a long outage of the models is one card that closes itself; the failed jobs are found by their index."""
from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest
from dashboard.console.inbox import failed, outage, stuck_signal
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from test_inbox_live_path_pg import MIGRATIONS, Queue, _arrive, conn  # noqa: F401
from test_inbox_resilience_pg import Dead, _pass
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import jobs
from vera_shared.inbox import receipt_store as store
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
CARDS = "SELECT task_id, status, next_action FROM room_tasks WHERE task_id LIKE $1"


async def _check() -> None:
    mark = await st.find(*stuck_signal.KEY) or {}
    await st.put(*stuck_signal.KEY, {**mark, "checked": "2020-01-01T00:00:00", "opened": "2020-01-01T00:00:00"})
    await stuck_signal.check()


async def _older(key: str, **over) -> None:
    """The outage began half an hour ago, the input is due again."""
    past = jobs.stamp(utc_naive_now() - timedelta(minutes=30))
    await st.put(jobs.INPUT, key, {**await st.find(jobs.INPUT, key), "retry_since": past,
                                   "due": jobs.stamp(utc_naive_now()), **over})


async def test_one_card_for_the_whole_outage_that_closes_itself(conn):  # noqa: F811
    key = str(await _arrive("Перенесите встречу на среду"))
    await _pass(Dead())
    await _check()
    assert not await conn.fetch(CARDS, "vera-model-outage-%")  # one short failure is not an outage
    await _older(key)
    for _ in range(3):
        await _check()
    [card] = await conn.fetch(CARDS, "vera-model-outage-%")
    assert card["status"] == "open" and "ждут: 1" in card["next_action"] and "среду" not in card["next_action"]

    # An outage keeps the input queued, without a second incident card.
    await _older(key, rechecks=100)
    await _pass(Dead())
    assert (await st.find(jobs.INPUT, key))["state"] == "fallback"
    await _check()
    assert not await conn.fetch(CARDS, "vera-inflow-stuck-%")

    await conn.execute("UPDATE events SET source_event_id='first'")
    await _arrive("Подготовьте договор")
    await _pass(Queue())
    await _check()
    [card] = await conn.fetch(CARDS, "vera-model-outage-%")
    assert card["status"] == "cancelled" and "opened" not in await st.find(*outage.KEY)
    assert not await conn.fetch(CARDS, "vera-inflow-stuck-%")
    assert (await st.find(jobs.INPUT, key))["state"] == "fallback"
    await _older(key)  # its pause, at most fifteen minutes, is over
    await _pass(Queue())
    assert (await st.find(store.RECEIPT, key))["decision"] == "action"


async def test_a_working_model_is_not_an_outage(conn):  # noqa: F811
    key = str(await _arrive("Перенесите встречу на среду"))
    await _pass(Dead())
    await _older(key)
    await conn.execute("UPDATE events SET source_event_id='first'")
    other = str(await _arrive("Подготовьте договор"))
    await st.put(jobs.INPUT, key, {**await st.find(jobs.INPUT, key), "due": "2099-01-01T00:00:00.000000"})
    await _pass(Queue())
    assert (await st.find(store.RECEIPT, other))["decision"] == "action"
    await _check()
    assert not await conn.fetch(CARDS, "vera-model-outage-%")


def _statements(name: str) -> list[str]:
    sql = re.sub(r"^(--|\\).*$", "", (MIGRATIONS / name).read_text(encoding="utf-8"), flags=re.M)
    return [part for part in map(str.strip, sql.split(";")) if part]


async def test_137_failed_jobs_are_read_by_the_index_and_rolled_back(conn):  # noqa: F811
    # the table stays for the next tests of the shard, so it has the columns of 021
    await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                       "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())")
    for _ in range(2):  # a repeated run changes nothing
        for statement in _statements("137_studio_failed_index.sql"):
            await conn.execute(statement)
    await conn.execute("RESET lock_timeout")
    await conn.executemany("INSERT INTO console_studio_items (kind, id, body) VALUES ('inbox_job', $1, $2::jsonb)", [
        (f"{n}", json.dumps({"state": "failed" if n % 1000 == 0 else "decided", "failed_at": "2026-12-25T00:00:00.000000",
                             "failed_why": "x"})) for n in range(100000, 103000)])
    await conn.execute("ANALYZE console_studio_items")
    query = select(Item.id).where(Item.kind.in_((jobs.INPUT, jobs.DELIVERY)), failed.IS_FAILED,
                                  failed.FAILED_AT >= "2026-12-01")
    sql = str(query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    plan = "\n".join(row[0] for row in await conn.fetch("EXPLAIN " + sql))
    assert "ix_studio_failed" in plan, plan
    found = await failed.find_failed(jobs.datetime(2026, 12, 25, 1), timedelta(days=2))
    assert {item["id"] for item in found} == {"100000", "101000", "102000"}
    for statement in _statements("rollback/137_studio_failed_index.down.sql"):
        await conn.execute(statement)
    assert not await conn.fetchval("SELECT count(*) FROM pg_indexes WHERE indexname = 'ix_studio_failed'")
