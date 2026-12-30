"""Сторож карточек: проход по комнате — observe пишет «сделал бы», enforce правит, off молчит."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.office.janitor import service
from vera_shared.office.janitor.notes import janitor_notes
from vera_shared.office.janitor.prs import PrRef, PrStatus
from vera_shared.office.policy.settings import list_guard_hits, set_guard_mode
from vera_shared.room import tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
PR = PrRef("zapleoceo/muai", 141)
DEPLOYED = PrStatus(merged=True, deployed=True, merge_sha="b2c82243" * 5,
                    deploy_run_url="https://github.com/zapleoceo/muai/actions/runs/1")


@pytest.fixture
def github(monkeypatch):
    asked: list[list[PrRef]] = []

    async def fake(refs, **_):
        asked.append(list(refs))
        return dict.fromkeys(refs, DEPLOYED)

    monkeypatch.setattr(service, "pr_statuses", fake)
    return asked


async def row_of(task_id: str) -> RoomTaskRow:
    async with get_session() as s:
        return await s.get(RoomTaskRow, ("main", task_id))


async def messages_for(task_id: str) -> list[RoomMessageRow]:
    async with get_session() as s:
        return list((await s.execute(select(RoomMessageRow).where(
            RoomMessageRow.task_id == task_id))).scalars())


async def seed() -> None:
    await tasks.open_task(room="main", task_id="done-pr", agent="acer", title="E7",
                          paths=None, next_action="выкатить " + " ".join(f"muai#{n}" for n in range(141, 153)))
    await tasks.open_task(room="main", task_id="gone", agent="acer", title="брошена",
                          paths=None)
    await tasks.claim(room="main", task_id="gone", agent="codex", lease_seconds=900)
    await tasks.open_task(room="main", task_id="fresh", agent="acer", title="новая",
                          paths=None)


async def enforce() -> None:
    await service.load_modes()
    await set_guard_mode("task_janitor", "enforce", expected_version=1,
                         changed_by="owner", reason="неделю смотрел «сделал бы»")


async def test_observe_journals_would_do_once_and_changes_nothing(sqlite_db, github):
    await seed()
    late = utc_naive_now() + timedelta(hours=8)
    out = await service.run_once(late)
    assert out["mode"] == "observe"
    assert sorted((v["task_id"], v["verdict"], v["applied"]) for v in out["verdicts"]) == [
        ("done-pr", "janitor_propose_close", False),
        ("gone", "janitor_return_to_pool", False)]
    assert github == [[PrRef("zapleoceo/muai", n) for n in range(141, 153)]]
    assert (await row_of("gone")).status == "in_progress"
    assert await messages_for("done-pr") == []
    hits = await list_guard_hits("task_janitor")
    assert any("muai#152" in h["data"]["reason"] for h in hits)
    assert all(h["mode"] == "observe" and not h["would_block"] for h in hits)
    again = await service.run_once(late + timedelta(minutes=15))
    assert again["verdicts"] == [] and len(await list_guard_hits("task_janitor")) == 2


async def test_enforce_pools_the_lost_holder_and_proposes_close_without_closing(
        sqlite_db, github):
    await seed()
    await enforce()
    out = await service.run_once(utc_naive_now() + timedelta(hours=8))
    assert {v["task_id"] for v in out["verdicts"] if v["applied"]} == {"done-pr", "gone"}
    gone = await row_of("gone")
    assert (gone.status, gone.lease_holder, gone.fencing_token) == ("open", None, 1)
    done = await row_of("done-pr")
    assert done.status == "open"  # закрывает владелец или создатель, не сторож
    [msg] = await messages_for("done-pr")
    assert (msg.from_agent, msg.to_agent, msg.status) == ("janitor", "acer", "request")
    assert "muai#141" in msg.body and "/actions/runs/1" in msg.body
    assert "сторож сам не закрывает" in msg.body


async def test_enforce_sets_waiting_with_decision_owner(sqlite_db, github):
    await tasks.open_task(room="main", task_id="wait", agent="acer", title="ждёт",
                          paths=None, next_action="sim: waiting_decision_owner=dima")
    await enforce()
    await service.run_once(utc_naive_now() + timedelta(hours=1))
    row = await row_of("wait")
    assert row.waiting_decision_owner == "dima" and row.waiting_until is not None
    assert row.waiting_reason.startswith("Сторож:")


async def test_off_does_not_look(sqlite_db, github):
    await seed()
    await service.load_modes()
    await set_guard_mode("task_janitor", "off", expected_version=1, changed_by="owner",
                         reason="шумит")
    out = await service.run_once(utc_naive_now() + timedelta(hours=8))
    assert out == {"mode": "off", "checked": 0, "verdicts": []} and github == []


async def test_console_note_is_latest_verdict(sqlite_db, github):
    await seed()
    late = utc_naive_now() + timedelta(hours=8)
    await service.run_once(late)
    notes = await janitor_notes([("main", "gone"), ("main", "fresh")], late)
    assert set(notes) == {("main", "gone")}
    note = notes[("main", "gone")]
    assert (note["verdict_label"], note["applied"]) == ("возврат в пул", False)
    assert "codex" in note["reason"]


async def _snapshot() -> tuple[list[tuple], list[int], list[int]]:
    from vera_shared.db.models_room import RoomTaskEventRow

    async with get_session() as s:
        cards = [tuple(getattr(r, c.key) for c in RoomTaskRow.__table__.columns)
                 for r in (await s.execute(select(RoomTaskRow).order_by(
                     RoomTaskRow.task_id))).scalars()]
        events = list((await s.execute(select(RoomTaskEventRow.id).order_by(
            RoomTaskEventRow.id))).scalars())
        msgs = list((await s.execute(select(RoomMessageRow.id).order_by(
            RoomMessageRow.id))).scalars())
    return cards, events, msgs


async def test_observe_changes_no_card_event_or_message_of_any_task(sqlite_db, github):
    """Dot #8990: до явного включения enforce сторож не трогает ни одну карточку —
    ни статус, ни аренду, ни ожидание, ни журнал, ни сообщения; растёт только «сделал бы»."""
    await seed()
    await tasks.open_task(room="main", task_id="wait", agent="acer", title="ждёт",
                          paths=None, next_action="waiting_decision_owner=dima")
    await tasks.open_task(room="main", task_id="live", agent="acer", title="в работе",
                          paths=None)
    await tasks.claim(room="main", task_id="live", agent="claude", lease_seconds=14400)
    before = await _snapshot()
    late = utc_naive_now() + timedelta(hours=8)
    for step in range(3):
        out = await service.run_once(late + timedelta(minutes=15 * step))
        assert out["mode"] == "observe"
        assert not any(v["applied"] for v in out["verdicts"])
    assert await _snapshot() == before
    hits = await list_guard_hits("task_janitor")
    assert {h["task_id"] for h in hits} == {"done-pr", "gone", "wait"}
    assert all(h["data"]["applied"] is False for h in hits)


async def test_janitor_events_are_service_and_janitor_is_not_an_executor(sqlite_db, github):
    """Совместная проверка с 079 (Dot #9038): каждое событие сторожа — source_kind=service,
    и пульт не показывает janitor исполнителем."""
    from dashboard.console.overview_repo import writer_kinds
    from dashboard.console.writer_kind import is_executor
    from vera_shared.db.models_room import RoomTaskEventRow

    await seed()
    await tasks.open_task(room="main", task_id="wait", agent="acer", title="ждёт",
                          paths=None, next_action="waiting_decision_owner=dima")
    await enforce()
    late = utc_naive_now() + timedelta(hours=8)
    out = await service.run_once(late)
    assert {v["verdict"] for v in out["verdicts"] if v["applied"]} == {
        "janitor_propose_close", "janitor_return_to_pool", "janitor_set_waiting"}
    async with get_session() as s:
        kinds = set((await s.execute(select(RoomTaskEventRow.source_kind).where(
            RoomTaskEventRow.agent == "janitor"))).scalars())
        writers = await writer_kinds(s, late - timedelta(days=7))
    assert kinds == {"service"}
    assert writers["janitor"] == frozenset({"service"})
    assert not is_executor("janitor", writers["janitor"])
