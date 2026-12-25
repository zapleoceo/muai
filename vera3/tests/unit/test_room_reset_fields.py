"""Что стирает каждый возврат в очередь и каждое закрытие карточки. Файл не зависит от общей функции."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard import pm_recovery
from dashboard.console import queue_view
from sqlalchemy import update
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.janitor.repository import return_to_pool
from vera_shared.office.janitor.rules import Verdict
from vera_shared.room import (
    forgotten_cards,
    questions,
    recovery,
    task_cancel,
    tasks,
    watchdog,
)
from vera_shared.room.attention import Attention
from vera_shared.room.owner_task_actions import continue_by_owner
from vera_shared.room.watchdog_rules import Action
from vera_shared.timeutil import utc_naive_now

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]
KEY = {"room": "main", "task_id": "x"}
FIELDS = ("lease_holder", "lease_until", "holder_session", "holder_account", "holder_instance",
          "holder_epoch", "pending_handoff_to", "next_checkpoint_at")
LEASE, SESSION, DEVICE = set(FIELDS[:2]), set(FIELDS[2:4]), set(FIELDS[4:6])
HANDOFF, CHECKPOINT = {"pending_handoff_to"}, {"next_checkpoint_at"}


async def held(*, live: bool = False, **extra) -> None:
    now = utc_naive_now()
    async with get_session() as s:
        s.add(RoomTaskRow(**KEY, title="t", created_by="claude", fencing_token=1, project="Vera", **{
            "status": "in_progress", "lease_holder": "claude", "holder_session": "s", "holder_account": "a",
            "lease_until": now + timedelta(hours=1 if live else -1), "holder_instance": None if live else "i",
            "holder_epoch": None if live else 1, "pending_handoff_to": "codex",
            "next_checkpoint_at": now - timedelta(minutes=5), **extra}))


async def erased() -> tuple[str, set[str]]:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, ("main", "x"))
        return row.status, {name for name in FIELDS if getattr(row, name) is None}


async def under_lock(act) -> None:
    async with get_session() as s:
        await act(s, await s.get(RoomTaskRow, ("main", "x"), with_for_update=True), utc_naive_now())


async def by_janitor():
    await held()
    await under_lock(lambda s, row, now: return_to_pool(s, row, Verdict("reopen", "r", "k"), now))


async def by_watchdog():
    await held()
    await under_lock(lambda s, row, now: watchdog._apply(s, row, Action("watchdog_action", "r", reopen=True), now))


async def by_owner():
    await held()
    await continue_by_owner(**KEY, reason="дальше")


async def by_answer():
    await held(live=True)
    asked = await questions.ask(**KEY, agent="claude", fencing_token=1, question="Какой цвет?")
    async with get_session() as s:
        await s.execute(update(RoomTaskRow).values(lease_until=utc_naive_now() - timedelta(minutes=1)))
    await questions.answer(**KEY, qid=asked["qid"], text="Синий")


async def by_pm():
    await held()
    label = Attention("lease_expired", "", None, None, None)
    done = []
    await under_lock(lambda s, row, now: _note(done, pm_recovery.recover(s, row, label, now)))
    assert done[0]


async def _note(done, call):
    done.append(await call)


async def by_forgotten():
    await held(pending_handoff_to=None)
    gone = RoomLeaseInstanceRow(instance_id="i", principal="claude", secret_sha256="0", client_info={})
    await under_lock(lambda s, row, now: forgotten_cards.return_cards(s, gone, now))


async def by_release(status, **extra):
    await held(live=True)
    await tasks.release(**KEY, agent="claude", fencing_token=1, status=status, **extra)


async def by_quota():
    await held(live=True, auto_pickup=True, pending_handoff_to=None)
    await tasks.release(**KEY, agent="claude", fencing_token=1, status="open", executor_quota_seconds=600)


async def by_cancel():
    await held(live=True)
    await task_cancel.cancel(**KEY, agent="claude", fencing_token=1, reason="не нужно")


async def by_recover():
    await held()
    await recovery.recover(**KEY, expected_fencing_token=1, run_ref="s", stop_source="session_closed_observed", stop_ref=None,
                           effects="нет", residual_risk_ack=True)


async def by_owner_start():
    await held(recovery_hold=True)
    await recovery.start(**KEY, expected_fencing_token=1, status="open")


NO_DEVICE = DEVICE  # прежний клиент без экземпляра: этих полей не было и до возврата
CASES = [
    (by_janitor, "open", LEASE | HANDOFF),
    (by_watchdog, "open", LEASE | HANDOFF),
    (by_answer, "open", LEASE | HANDOFF | NO_DEVICE),
    (by_owner, "open", LEASE),
    (by_owner_start, "open", set()),
    (by_forgotten, "open", LEASE | SESSION | DEVICE | CHECKPOINT | HANDOFF),
    (by_pm, "open", set(FIELDS)),
    (lambda: by_release("open"), "open", LEASE | HANDOFF | NO_DEVICE),
    (by_quota, "open", LEASE | HANDOFF | NO_DEVICE | CHECKPOINT),
    (lambda: by_release("blocked"), "blocked", LEASE | HANDOFF | NO_DEVICE),
    (lambda: by_release("done"), "done", LEASE | HANDOFF | NO_DEVICE),
    (by_cancel, "cancelled", LEASE | HANDOFF | NO_DEVICE),
    (by_recover, "in_progress", LEASE | SESSION | HANDOFF),
]
NAMES = ["janitor", "watchdog", "answer", "owner_continue", "owner_start", "forgotten", "pm", "release_open",
         "release_quota", "release_blocked", "release_done", "cancel", "recover"]


@pytest.mark.parametrize(("act", "status", "cleared"), CASES, ids=NAMES)
async def test_fields_erased_by(act, status, cleared):
    await act()
    assert await erased() == (status, cleared)



async def test_the_board_names_the_same_reason_after_the_return():
    """Второй причины у переходов нет: доска читает её из полей ожидания, возврат их не трогает."""
    until = utc_naive_now() + timedelta(days=1)
    await held(waiting_until=until, waiting_reason="Ждёт: ответ поставщика", depends_on=["dep"])
    async with get_session() as s:
        s.add(RoomTaskRow(room="main", task_id="dep", title="d", created_by="claude", project="Vera", paths=[]))

    async def shown():
        [item] = [i for i in (await queue_view.queue_view("active")).items if i.task_id == "x"]
        return item.attention_reason, item.waiting_until, item.waits_for and item.waits_for.kind

    before = await shown()
    assert before[0] == "Ждёт: ответ поставщика"
    await under_lock(lambda s, row, now: return_to_pool(s, row, Verdict("reopen", "r", "k"), now))
    assert await erased() == ("open", LEASE | HANDOFF)
    assert await shown() == before
