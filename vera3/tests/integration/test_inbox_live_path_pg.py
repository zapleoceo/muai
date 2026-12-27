"""PostgreSQL: the whole live path of one input.

Входящее → решение диспетчера → карточка → взятие → проверка ОТК → закрытие → сообщение владельцу.
Поддельные только модель, служба контекста и Telegram. Поломка боевой ветки разбора роняет этот тест.
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import asyncpg
import pytest
import pytest_asyncio
from bot_telegram.office_notice_worker import send_next_notice
from dashboard.console.inbox import worker
from dashboard.console.studio_team import state as st
from server_dispatcher import live
from server_dispatcher.queue_client import QueueResult
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.inbox import jobs
from vera_shared.inbox import receipt_store as store
from vera_shared.inbox import repo as items
from vera_shared.inbox.alarm import mail_alarm
from vera_shared.inbox.dispatch_core.context_client import ContextResult
from vera_shared.inbox.dispatch_core.decide import Ports
from vera_shared.inbox.dispatch_core.owner_rules import OwnerRules
from vera_shared.inbox.parity import mismatches
from vera_shared.inbox.runtime_rapid import handover, rapid
from vera_shared.ingest import insert_events
from vera_shared.room import qa_no_code
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.office_notice import manage_notice, notice_status
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lifecycle import release
from vera_shared.room.task_take import claim
from vera_shared.timeutil import utc_naive_now

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"
ROOM = "main"  # the closure notice (065) serves only the owner's Office room
EXECUTOR, REVIEWER = "claude-duet", "dot"
RESULT = "Встречу перенесли на среду, участников предупредили."


def _test_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    return url


class Context:
    async def event(self, event_id: int, budget_ms: int) -> ContextResult:
        return ContextResult({"thread": [{"text": "Перенесите встречу на среду"}]}, "ok")


class Queue:
    queue = "agent.office"

    def __init__(self, reaction: str = "assign") -> None:
        self.calls: list[str] = []
        self.reaction = reaction

    async def readiness_error(self) -> str | None:
        return None

    async def ask(self, messages: list[dict[str, str]], deadline_s: float, idem_key: str) -> QueueResult:
        self.calls.append(idem_key)
        return QueueResult("ok", 1, text=json.dumps({"reaction": self.reaction, "confidence": 0.97}),
                           route={"queue": self.queue, "version": 1})


async def rules() -> OwnerRules:
    return OwnerRules(text="", version="test", origin="test")


async def _schema(conn: asyncpg.Connection, pg_schema_reset, engine) -> None:
    """The real inbox triggers (087, 091, 092) and the closure outbox (065) over an empty schema."""
    async with engine.begin() as db:
        await pg_schema_reset(db)
    await conn.execute("DROP TABLE IF EXISTS inbox_attempts; DROP TABLE IF EXISTS inbox_items; "
                       "DROP TABLE IF EXISTS office_notice")
    for name in ("087_inbox_dispatch.sql", "090_inbox_items.sql", "091_inbox_items_mirror.sql",
                 "092_owner_actions.sql", "065_office_notice.sql"):
        sql = (MIGRATIONS / name).read_text(encoding="utf8")
        await conn.execute("\n".join(x for x in sql.splitlines() if not x.startswith("\\")))
    await conn.execute("ALTER TABLE inbox_items ADD personal boolean")  # 124


@pytest_asyncio.fixture
async def conn(pg_schema_reset, monkeypatch):
    """The production switches over the real triggers; the connection reads what the path wrote."""
    url = _test_url()
    # The default of the tests is the production path; a rollback there must be visible here.
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    monkeypatch.delenv("INBOX_STORE", raising=False)  # inbox_items is the truth, as in production
    assert store.mode() == "tables"
    await close_engine()
    engine = await init_engine(url)
    link = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        await _schema(link, pg_schema_reset, engine)
        await worker.configure(True)
        assert await jobs.activate()
        yield link
    finally:
        await link.execute("""
            DROP TRIGGER IF EXISTS inbox_dispatch_event ON events;
            DROP TRIGGER IF EXISTS inbox_dispatch_task ON room_task_events;
            DROP FUNCTION IF EXISTS inbox_dispatch_enqueue();
            DROP TABLE IF EXISTS office_notice;
            DROP FUNCTION IF EXISTS office_notice_on_done() CASCADE;
        """)
        await link.close()
        await close_engine()


async def _arrive(text: str) -> int:
    """Входящее: запись ингестора, задание ставит триггер 087."""
    now = utc_naive_now()
    return (await insert_events([{
        "source": "telegram", "source_event_id": "live-path", "account": "fixture",
        "project": "personal", "content_text": text,
        "occurred_at": now, "received_at": now, "triage_status": "pending"}]))[0]["event_id"]


async def _decide(queue: Queue):
    """Решение: код живого диспетчера, тот же вызов, что в службе."""
    receipt, _, fault = await live._handle(Ports(Context(), queue, rules), await jobs.reserve(jobs.INPUT), process_event=rapid.process_event)
    assert fault is None and len(queue.calls) == 1
    return receipt


@pytest.mark.asyncio
async def test_input_reaches_the_owner_through_the_live_path(conn):
    ident = await _arrive("Перенесите встречу на среду и предупредите участников")
    key = f"vera-inbox-{ident}"

    queue = Queue()
    receipt = await _decide(queue)
    assert receipt is not None and receipt.task_id == key
    kept = await st.find(store.RECEIPT, str(ident))
    assert (kept["decision"], kept["task_id"], kept["dispatcher_reaction"]) == ("action", key, "assign")
    item = await items.get("event", str(ident))  # the reader of the console: the author is in the receipt
    assert (item.task_id, item.decision, item.reaction) == (key, "action", "assign")
    assert item.decided_by.startswith("queue:agent.office")
    assert await mismatches() == (0, [])

    # Карточка: открыта, ссылается на входящее; PM требует ОТК.
    card = await conn.fetchrow("SELECT status, auto_pickup, refs FROM room_tasks WHERE room=$1 AND task_id=$2",
                               ROOM, key)
    assert card["status"] == "open" and card["auto_pickup"]
    refs = json.loads(card["refs"])
    assert any(r.get("kind") == "event" and r.get("ref") == str(ident) for r in refs)
    async with get_session() as db:
        await record_event(db, room=ROOM, task_id=key, kind="qa_required", agent="office_dashboard",
                           source_kind="service", data={"role": "developer", "qa_required": True})

    # Взятие исполнителем.
    duet = await register_instance(principal=EXECUTOR, session="Duet", label="Duet")
    held = await claim(room=ROOM, task_id=key, agent=EXECUTOR, session="Duet", lease_seconds=900,
                       instance=duet["instance"])
    lease = {"room": ROOM, "task_id": key, "agent": EXECUTOR, "fencing_token": held["fencing_token"],
             "instance": duet["instance"]}

    # Проверка: без заключения ОТК карточку не закрыть; заключение даёт независимый проверяющий.
    with pytest.raises(TaskBusy, match="ОТК"):
        await release(**lease, status="done", owner_result=RESULT)
    checked = await qa_no_code.confirm_no_code(room=ROOM, task_id=key, reviewer=REVIEWER,
                                               reason="Перенос встречи сделан в календаре, код не менялся")
    assert checked["status"] == qa_no_code.NO_CODE

    # Закрытие с итогом для владельца.
    assert (await release(**lease, status="done", owner_result=RESULT))["status"] == "done"
    done = await conn.fetchval("SELECT max(id) FROM room_task_events WHERE room=$1 AND task_id=$2 "
                               "AND kind='done'", ROOM, key)
    assert await conn.fetchval("SELECT state FROM office_notice WHERE event_id=$1", done) == "pending"

    # Сообщение владельцу: координатор разрешает, бот отправляет один раз.
    allowed = await manage_notice(agent="dot", task_id=key, event_id=done, action="allow", result=RESULT,
                                  check="", start="", spent="")
    assert allowed["state"] == "ready"
    send = AsyncMock(return_value=4242)
    cut = datetime.now(UTC) - timedelta(minutes=5)
    assert await send_next_notice(send, cut)
    assert not await send_next_notice(send, cut)
    send.assert_awaited_once()
    for part in send.await_args.args:
        assert RESULT in part and f"#task:{ROOM}:{key}" in part
    assert await notice_status(key) == {"event_id": done, "state": "sent", "attempts": 1, "message_id": 4242}


@pytest.mark.asyncio
async def test_a_threat_becomes_a_card_and_one_alarm_to_the_owner(conn):
    """With this path broken the owner gets a question and no alarm."""
    ident = await _arrive("Кто-то вошёл в кабинет с нового устройства")
    key = f"vera-inbox-{ident}"
    receipt = await _decide(Queue("security_alert"))
    assert receipt is not None and receipt.task_id == key
    kept = await st.find(store.RECEIPT, str(ident))
    assert (kept["decision"], kept["task_id"], kept["handover"]) == ("action", key, handover.ALARM)
    item = await items.get("event", str(ident))
    assert (item.task_id, item.reaction) == (key, "security_alert")
    assert await mismatches() == (0, [])
    card = await conn.fetchrow("SELECT status, project, priority FROM room_tasks WHERE room=$1 AND task_id=$2",
                               ROOM, key)
    assert (card["status"], card["project"], card["priority"]) == ("open", handover.PRIVATE, 1)
    seen = []
    assert await mail_alarm(utc_naive_now(), lambda alarm: seen.append(alarm) or ("тревога", "тревога"))
    assert [(alarm.event_id, alarm.task_id) for alarm in seen] == [(ident, key)]
    assert not await mail_alarm(utc_naive_now(), lambda alarm: ("тревога", "тревога"))
