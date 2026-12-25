"""PostgreSQL: миграция 145. Прежние записи `hub/X` принадлежат X: ОТК, входящие, передача, вход."""
from __future__ import annotations

from datetime import timedelta

import asyncpg
import pytest
import pytest_asyncio
from test_finance_tables_pg import _sql, _test_url
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_office_discipline import OfficeDisciplineLogRow  # noqa: F401  таблица для наката
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import handoff, messages, qa, tasks
from vera_shared.room.lease_instances import (
    RegistrationConflict,
    register_instance,
    resolve_instance,
)
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
UP, DOWN = "145_hub_agent_names.sql", "rollback/145_hub_agent_names.down.sql"
SHA = "a" * 40


@pytest_asyncio.fixture
async def rename(pg_schema_reset):
    """Накатывает миграцию дважды: повтор ничего не меняет."""
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))

    async def run() -> None:
        await conn.execute(_sql(UP))
        await conn.execute(_sql(UP))

    async with engine.begin() as db:
        await pg_schema_reset(db)
    run.conn = conn
    yield run
    await conn.close()
    await close_engine()


async def _post(mid: str, sender: str, to: str | None, session: str | None = None) -> int:
    row, _ = await messages.post_message(room="main", message_id=mid, from_agent=sender, body=mid, to_agent=to,
                                         from_session=session)
    return row["id"]


async def _read(agent: str, up_to: int) -> None:
    await messages.ack(agent=agent, room="main", consumer="default", up_to_id=up_to)


async def _inbox(agent: str) -> list[str]:
    items, _ = await messages.inbox(agent=agent, room="main", consumer="default", limit=50)
    return [m["message_id"] for m in items]


async def _card(task_id: str, holder: str) -> None:
    async with get_session() as s:
        s.add(RoomTaskRow(room="main", task_id=task_id, title="t", created_by="owner", status="in_progress",
                          fencing_token=3, paths=[], lease_holder=holder, project="Vera", priority=1,
                          lease_until=utc_naive_now() + timedelta(minutes=30), personal=False))


async def test_the_author_cannot_review_its_own_work_under_the_other_name(rename):
    await _card("Q1", "hub/claude-duet")
    async with get_session() as s:
        s.add(RoomTaskEventRow(room="main", task_id="Q1", kind="qa_required", agent="owner", fencing_token=3,
                               data={"qa_required": True}))
    sent = await qa.submit(room="main", task_id="Q1", agent="hub/claude-duet", fencing_token=3, repo="muai", pr=1, sha=SHA)
    await rename()
    with pytest.raises(tasks.TaskBusy):
        await qa.take("main", "Q1", sent["revision"], SHA, "claude-duet")
    await tasks.claim(room="main", task_id="Q1", agent="claude-duet", lease_seconds=600)
    assert [row["task_id"] for row in await qa.pending("main")] == ["Q1"]


async def test_the_reviewer_in_the_journal_is_the_agent_itself(rename):
    await _card("R1", "claude")
    verdict = {"repo": "muai", "sha": SHA, "reviewed_by": "hub/claude", "ci_status": "success", "review": "ok"}
    async with get_session() as s:
        s.add(RoomTaskEventRow(room="main", task_id="R1", kind="qa_passed", agent="hub/claude", fencing_token=3,
                               data=verdict))
    await rename()
    assert await qa.prior_verdict("main", "R1", "muai", SHA, "claude") is None
    kept = await qa.prior_verdict("main", "R1", "muai", SHA, "codex")
    assert kept["reviewed_by"] == "claude" and kept["reason"] == "ok"


async def test_a_letter_unread_under_the_old_name_is_not_lost(rename):
    await _post("unread", "codex", "hub/claude")
    await _read("claude", await _post("read", "codex", "claude"))
    await _read("hub/claude", 0)
    await rename()
    assert await _inbox("claude") == ["unread", "read"]


async def test_letters_read_under_the_old_name_do_not_return(rename):
    await _read("claude", await _post("first", "codex", "claude"))
    await _read("hub/claude", await _post("second", "codex", "hub/claude"))
    await _post("fresh", "codex", "claude")
    await rename()
    assert await _inbox("claude") == ["fresh"]


async def test_a_direct_letter_below_the_old_cursor_is_not_lost(rename):
    await _read("claude", 0)
    await _post("direct", "codex", "claude")
    await _read("hub/claude", await _post("old", "codex", "hub/claude"))
    await rename()
    assert "direct" in await _inbox("claude")


async def test_a_lone_cursor_and_the_session_address_move(rename):
    await _post("old", "hub/claude", "codex", session="S1")
    await _post("new", "claude", "codex", session="S1")
    await _read("hub/claude", await _post("seen", "codex", "hub/claude"))
    await _post("to-session", "codex", "S1")
    await rename()
    assert await _inbox("claude") == ["to-session"]
    assert not await rename.conn.fetchval("SELECT count(*) FROM room_cursors WHERE agent LIKE 'hub/%'")
    assert await rename.conn.fetchval("SELECT count(*) FROM room_messages") == 4


async def test_a_handoff_offered_to_the_old_name_is_accepted(rename):
    await _card("H1", "codex")
    await handoff.offer(room="main", task_id="H1", agent="codex", fencing_token=3, to_agent="hub/claude")
    await rename()
    assert (await handoff.accept(room="main", task_id="H1", agent="claude"))["lease_holder"] == "claude"


async def test_the_old_entry_keeps_working(rename):
    old = await register_instance(principal="hub/claude", session="S1", issue_recovery=True)
    await tasks.claim(room="main", task_id="L1", agent="hub/claude", lease_seconds=600, instance=old["instance"])
    await rename()
    async with get_session() as s:
        assert await resolve_instance(s, "claude", old["instance"])
    held = await tasks.claim(room="main", task_id="L1", agent="claude", lease_seconds=600, instance=old["instance"])
    assert held["lease_holder"] == "claude"
    assert await register_instance(principal="claude", session="S1", recovery=old["recovery_key"])


async def test_one_session_under_both_names_stays_with_the_latest_entry(rename):
    direct = await register_instance(principal="dot", session="DOT", issue_recovery=True)
    hub = await register_instance(principal="hub/dot", session="dot", issue_recovery=True)
    other = await register_instance(principal="dot", session="Other", issue_recovery=True)
    await rename.conn.execute("UPDATE room_lease_instances SET last_seen_at = last_seen_at - interval '1 hour' "
                              "WHERE instance_id = $1", direct["instance"].partition("~")[0])
    await rename()
    with pytest.raises(RegistrationConflict):
        await register_instance(principal="dot", session="DOT", recovery=direct["recovery_key"])
    assert await register_instance(principal="dot", session="dot", recovery=hub["recovery_key"])
    assert await register_instance(principal="dot", session="Other", recovery=other["recovery_key"])


async def test_rollback_removes_only_the_record_of_the_run(rename):
    await _post("old", "hub/claude", "codex")
    await rename()
    await rename.conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, note TEXT)")
    await rename.conn.execute("INSERT INTO schema_migrations (version) VALUES ('145_hub_agent_names') ON CONFLICT DO NOTHING")
    await rename.conn.execute(_sql(DOWN))
    assert not await rename.conn.fetchval("SELECT count(*) FROM schema_migrations WHERE version = '145_hub_agent_names'")
    assert await rename.conn.fetchval("SELECT from_agent FROM room_messages") == "claude"
