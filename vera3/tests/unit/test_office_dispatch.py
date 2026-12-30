"""Диспетчер офиса: пост, ожидание квитанции доставки, повтор, блок, без «Взял: vera»."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from bot_telegram import (
    dispatch_delivery,
    dispatch_handoff,
    dispatch_state,
    dispatcher,
    help_worker,
    voice_step,
    voice_worker,
)
from bot_telegram.dispatcher import dispatch_one
from gateway.voice_command import accept_voice_command
from legacy_cards import legacy_jira_cards
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import intake
from vera_shared.office.acl import OfficePrincipal
from vera_shared.room import handoff, tasks
from vera_shared.room.messages import post_message
from vera_shared.room.task_queue import next_task
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.hold import ask_owner_once
from vera_shared.voice_help.tracking import task_holder
from voice_help_kit import (
    OWNER,
    ROOM,
    SECRET,
    Recorder,
    answer,
    help_cmd,
    messages_in,
    tasks_in,
)

pytestmark = pytest.mark.asyncio
uses_db = pytest.mark.usefixtures("sqlite_db")


@pytest.fixture(autouse=True)
def _test_room(monkeypatch):
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)


async def _open(task_id: str = "T1", *, refs: list[dict] | None = None, project: str = "Vera",
                title: str = "починить бота", agent: str = "vera") -> None:
    await tasks.open_task(room=ROOM, task_id=task_id, agent=agent, title=title, paths=None,
                          project=project, priority=1, auto_pickup=True, refs=refs)


def _dispatch_msgs(msgs):
    return [m for m in msgs if m.message_id.startswith("dispatch-")]


@uses_db
async def test_empty_queue_makes_no_writes():
    assert await dispatch_one() is False
    assert await messages_in(ROOM) == [] and await tasks_in(ROOM) == []


async def _office_card(monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    monkeypatch.setenv("OFFICE_AUTO_PICKUP", "1")
    made = await intake.create_task(
        OfficePrincipal(name="dot", project="Vera"), "test-exclusive",
        "ordinary", "ordinary", {"channel": "chatgpt"}, {"channel": "chatgpt"})
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (ROOM, made["task_id"]))
        row.responsible = "Server_Dispatcher"
    return made["task_id"]


@uses_db
async def test_office_intake_not_leased_by_voice_fallback(monkeypatch):
    task_id = await _office_card(monkeypatch)
    assert not await dispatch_one()
    assert not _dispatch_msgs(await messages_in(ROOM))
    held = await next_task(room=ROOM, agent="dot", project="Vera", session="Acer_Vera",
                           account=None, lease_seconds=60)
    assert held["task_id"] == task_id


@uses_db
@pytest.mark.parametrize("creator", ["claude", "dot", "claude-duet"])
async def test_agent_card_is_left_to_its_responsible(creator):
    await _open("AGENT-1", agent=creator)
    assert not await dispatch_one()
    assert not _dispatch_msgs(await messages_in(ROOM))
    held = await next_task(room=ROOM, agent=creator, project="Vera", session=None,
                           account=None, lease_seconds=60)
    assert held["task_id"] == "AGENT-1"


@uses_db
@pytest.mark.parametrize("ack", [True, False])
async def test_legacy_office_receipt_wait(monkeypatch, ack):
    task_id = await _office_card(monkeypatch)
    held = await tasks.claim(room=ROOM, task_id=task_id, agent="vera", lease_seconds=60)
    await dispatch_delivery._attempt(held)
    if ack:
        await _ack(task_id)
    assert await dispatch_one()
    assert not await dispatch_one()
    assert len(_dispatch_msgs(await messages_in(ROOM))) == 1
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (ROOM, task_id))
        assert row.responsible == "Server_Dispatcher"
        if ack:
            assert row.pending_handoff_to == "dot"
        else:
            assert row.status == "open" and row.lease_holder is None
            assert row.waiting_reason is None and row.waiting_until is None


@uses_db
async def test_a_delivered_attested_card_goes_back_without_the_wait_for_its_receipt(monkeypatch):
    task_id = await _office_card(monkeypatch)
    held = await tasks.claim(room=ROOM, task_id=task_id, agent="vera", lease_seconds=60)
    await dispatch_delivery._attempt(held)
    await _ack(task_id)
    attested = AsyncMock(return_value=True)
    for module in (dispatch_delivery, dispatch_handoff):
        monkeypatch.setattr(module, "is_attested", attested)
    assert await dispatch_one()
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (ROOM, task_id))
    assert (row.status, row.lease_holder, row.waiting_until, row.waiting_reason) == ("open", None, None, None)


@uses_db
async def test_only_marked_veranda_task_is_dispatched(monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "169510539")
    monkeypatch.setenv("OFFICE_OWNER_DISPATCH_CHATS", "-1002884053196")
    await _open("other", project="Veranda")
    await _open("forged", project="Veranda", refs=[
        {"kind": "source", "ref": "owner_dispatch: dot"}])
    made = await intake.create_task(
        OfficePrincipal(name="veranda_bot", project="Veranda"), "tg--1002884053196-12885",
        "owner request", "owner request",
        {"channel": "telegram", "chat": "-1002884053196", "message": 12885,
         "from_id": 169510539},
        {"channel": "telegram", "chat": "-1002884053196", "reply_to": 12885})
    # Приём больше не повышает карточку по origin (T2): маркер ставит исполнитель вручную,
    # а диспетчер по-прежнему сверяет неизменяемый origin.
    held = await tasks.claim(room=ROOM, task_id=made["task_id"], agent="alice",
                             lease_seconds=300)
    await tasks.update(room=ROOM, task_id=made["task_id"], agent="alice",
                       fencing_token=held["fencing_token"], auto_pickup=True,
                       refs=[{"kind": "source", "ref": "owner_dispatch: dot"}])
    await tasks.release(room=ROOM, task_id=made["task_id"], agent="alice",
                        fencing_token=held["fencing_token"], status="open")
    assert await dispatch_one() is True
    assert [m.message_id for m in _dispatch_msgs(await messages_in(ROOM))] == [
        f"dispatch-{made['task_id']}"]


@uses_db
async def test_mutable_refs_cannot_authorize_non_owner_office_task(monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "169510539")
    monkeypatch.setenv("OFFICE_OWNER_DISPATCH_CHATS", "-1002884053196")
    made = await intake.create_task(
        OfficePrincipal(name="veranda_bot", project="Veranda"), "foreign-1", "foreign",
        "foreign", {"channel": "telegram", "chat": "-1002884053196", "message": 9,
                    "from_id": 777},
        {"channel": "telegram", "chat": "-1002884053196", "reply_to": 9})
    held = await tasks.claim(room=ROOM, task_id=made["task_id"], agent="alice",
                             lease_seconds=300)
    await tasks.update(room=ROOM, task_id=made["task_id"], agent="alice",
                       fencing_token=held["fencing_token"], auto_pickup=True,
                       refs=[{"kind": "source", "ref": "owner_dispatch: dot"}])
    await tasks.release(room=ROOM, task_id=made["task_id"], agent="alice",
                        fencing_token=held["fencing_token"], status="open")
    assert await dispatch_one() is True
    assert _dispatch_msgs(await messages_in(ROOM)) == []
    row = next(t for t in await tasks_in(ROOM) if t.task_id == made["task_id"])
    assert row.status == "blocked"


async def test_slow_brain_does_not_hold_dispatch_loop():
    brain_started = asyncio.Event()
    brain_release = asyncio.Event()
    dispatched = asyncio.Event()

    async def slow_command(*args):
        brain_started.set()
        await brain_release.wait()
        return True

    async def dispatch():
        dispatched.set()
        return True

    with patch.object(voice_worker, "revive_stale", AsyncMock()), \
         patch.object(voice_worker, "notify_failed", AsyncMock()), \
         patch.object(voice_worker, "track_help", AsyncMock()), \
         patch.object(voice_worker, "deliver_notices", AsyncMock()), \
         patch.object(voice_worker, "process_one", slow_command), \
         patch.object(dispatcher, "dispatch_one", dispatch):
        workers = [asyncio.create_task(voice_worker.run_forever(AsyncMock(), OWNER))]
        try:
            # The order of events proves independence; the deadline only guards against a hang.
            async with asyncio.timeout(10):
                await brain_started.wait()
                workers.append(asyncio.create_task(dispatcher.run_forever(OWNER)))
                await dispatched.wait()
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)


async def _ack(task_id: str = "T1", *, who: str = "dot", status: str = "ack",
               reply_to: str | None = None) -> None:
    await post_message(room=ROOM, message_id=f"r-{who}-{status}-{task_id}", from_agent=who,
                       to_agent="vera", task_id=task_id, status=status, body="ок",
                       in_reply_to=reply_to or f"dispatch-{task_id}")


class Clock:
    def __init__(self) -> None:
        self.now = utc_naive_now()

    def __call__(self):
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    for module in (dispatcher, dispatch_delivery, dispatch_handoff):
        monkeypatch.setattr(module, "utc_naive_now", c)
    monkeypatch.setattr(dispatch_state.random, "uniform", lambda a, b: 1.0)
    return c


@uses_db
async def test_post_success_is_not_receipt_task_stays_claimed_waiting():
    await _open(refs=[{"kind": "source", "ref": "result_recipient: dot"}])
    assert await dispatch_one() is True
    msgs = _dispatch_msgs(await messages_in(ROOM))
    assert len(msgs) == 1
    m = msgs[0]
    assert (m.message_id, m.to_agent, m.task_id, m.from_agent, m.status) == (
        "dispatch-T1", "dot", "T1", "vera", "request")
    assert "origin: vera" in m.body and "починить бота" in m.body
    (row,) = await tasks_in(ROOM)
    assert row.status == "in_progress" and row.lease_holder == "vera"
    assert row.waiting_until is not None
    assert any(r["ref"] == "dispatched: dispatch-T1" for r in row.refs)
    assert await dispatch_one() is False  # срок не пришёл, квитанции нет


@uses_db
async def test_receipt_offers_handoff_keeps_vera_lease_and_no_more_posts():
    await _open()
    await dispatch_one()
    await _ack()
    assert await dispatch_one() is True
    (row,) = await tasks_in(ROOM)
    assert row.status == "in_progress" and row.lease_holder == "vera"
    assert row.pending_handoff_to == "dot"
    assert row.estimate_hours is None
    assert any(r["ref"] == "handoff_offered: dot" for r in row.refs)
    assert row.lease_until > utc_naive_now() + timedelta(seconds=dispatch_state.LEASE_S)
    assert await dispatch_one() is False
    assert len(_dispatch_msgs(await messages_in(ROOM))) == 1


@uses_db
async def test_result_receipt_and_foreign_acks_are_not_delivery_receipt():
    await _open()
    await dispatch_one()
    await _ack(status="done")  # результат исполнения, не доставка
    await _ack(who="codex")  # не получатель
    await _ack(reply_to="dispatch-OTHER")  # ответ на другое сообщение
    assert await dispatch_one() is False
    (row,) = await tasks_in(ROOM)
    assert row.status == "in_progress" and row.lease_holder == "vera"


@uses_db
async def test_no_receipt_retries_after_backoff_same_message_id(clock):
    await _open()
    await dispatch_one()
    clock.advance(dispatch_state.RECEIPT_WAIT_S - 1)
    assert await dispatch_one() is False
    clock.advance(2)
    assert await dispatch_one() is True  # повтор
    (row,) = await tasks_in(ROOM)
    assert any(r["ref"] == "dispatch_attempts: 2" for r in row.refs)
    assert row.status == "in_progress"
    assert len(_dispatch_msgs(await messages_in(ROOM))) == 1  # тот же id — дедуп
    clock.advance(dispatch_state.RECEIPT_WAIT_S * 2 + 1)
    await _ack()
    assert await dispatch_one() is True
    (row,) = await tasks_in(ROOM)
    assert row.pending_handoff_to == "dot" and row.lease_holder == "vera"


@uses_db
async def test_three_misses_block_task_visibly(clock):
    await _open()
    await dispatch_one()
    for attempt in (1, 2):
        clock.advance(dispatch_state.RECEIPT_WAIT_S * 2 ** attempt)
        assert await dispatch_one() is True
    clock.advance(dispatch_state.RECEIPT_WAIT_S * 8)
    assert await dispatch_one() is True
    (row,) = await tasks_in(ROOM)
    assert row.status == "blocked" and row.note == dispatch_state.BLOCKED_NOTE
    assert row.lease_holder is None
    assert await dispatch_one() is False
    assert len(_dispatch_msgs(await messages_in(ROOM))) == 1


@uses_db
async def test_restart_with_expired_lease_continues_without_duplicate():
    await _open()
    await dispatch_one()
    await _ack()
    async with get_session() as s:  # «процесс лежал»: аренда истекла
        row = await s.get(RoomTaskRow, (ROOM, "T1"))
        row.lease_until = utc_naive_now() - timedelta(seconds=5)
    assert await dispatch_one() is True
    (row,) = await tasks_in(ROOM)
    assert row.pending_handoff_to == "dot" and row.lease_holder == "vera"
    assert len(_dispatch_msgs(await messages_in(ROOM))) == 1


@uses_db
async def test_many_dispatched_tasks_do_not_starve_new_one():
    for i in range(55):
        await _open(f"D{i:02d}", refs=[{"kind": "source", "ref": "dispatched: dispatch-x"}])
    await _open("NEW")
    assert await dispatch_one() is True
    assert [m.task_id for m in _dispatch_msgs(await messages_in(ROOM))] == ["NEW"]


@uses_db
async def test_default_recipient_is_dot_and_custom_recipient_honoured():
    await _open("T1")
    await _open("T2", refs=[{"kind": "source", "ref": "result_recipient: codex"}])
    assert await dispatch_one() and await dispatch_one()
    to = {m.task_id: m.to_agent for m in _dispatch_msgs(await messages_in(ROOM))}
    assert to == {"T1": "dot", "T2": "codex"}


@uses_db
async def test_idempotent_on_repeat():
    await _open()
    assert await dispatch_one() is True
    assert await dispatch_one() is False
    assert len(_dispatch_msgs(await messages_in(ROOM))) == 1


@uses_db
async def test_restart_after_post_before_ref_does_not_duplicate_post():
    await _open()
    task = await next_task(room=ROOM, agent="vera", project="Vera", lease_seconds=60,
                           session=None, account=None)
    await dispatch_delivery._post(task)  # процесс «упал» до ref и release
    await tasks.release(room=ROOM, task_id="T1", agent="vera",
                        fencing_token=task["fencing_token"], status="open")
    assert await dispatch_one() is True
    assert len(_dispatch_msgs(await messages_in(ROOM))) == 1
    (row,) = await tasks_in(ROOM)
    assert any(r["ref"].startswith("dispatched:") for r in row.refs)
    assert row.status == "in_progress"


@uses_db
async def test_held_task_with_open_question_is_skipped():
    await _open()
    await ask_owner_once(ROOM, "T1")
    assert await dispatch_one() is False
    assert _dispatch_msgs(await messages_in(ROOM)) == []


@uses_db
async def test_other_project_and_held_lease_are_skipped():
    with legacy_jira_cards():
        await _open("T1", project="itstep")
    await _open("T2")
    held = await tasks.claim(room=ROOM, task_id="T2", agent="codex", lease_seconds=600)
    assert held["status"] == "in_progress"
    assert await dispatch_one() is False


@uses_db
async def test_fencing_respected_when_lease_lost():
    await _open()

    async def steal(task):
        await tasks.release(room=ROOM, task_id="T1", agent="vera",
                            fencing_token=task["fencing_token"], status="open")
        await tasks.claim(room=ROOM, task_id="T1", agent="codex", lease_seconds=600)
        return "dispatch-T1"

    with patch.object(dispatch_delivery, "_post", steal):
        assert await dispatch_one() is True
    (row,) = await tasks_in(ROOM)
    assert row.lease_holder == "codex" and row.status == "in_progress"
    assert not any(r["ref"].startswith("dispatched:") for r in row.refs)


@uses_db
async def test_post_failures_count_with_backoff_then_block(clock):
    await _open()
    with patch.object(dispatch_delivery, "_post", AsyncMock(side_effect=RuntimeError("down"))):
        assert await dispatch_one() is True
        (row,) = await tasks_in(ROOM)
        assert row.status == "in_progress" and not any(
            r["ref"].startswith("dispatched:") for r in row.refs)
        assert await dispatch_one() is False  # не горячий цикл: ждёт паузу
        for attempt in (2, 3):
            clock.advance(dispatch_state.RECEIPT_WAIT_S * 2 ** attempt)
            assert await dispatch_one() is True
            (row,) = await tasks_in(ROOM)
            assert any(r["ref"] == f"dispatch_attempts: {attempt}" for r in row.refs)
        clock.advance(dispatch_state.RECEIPT_WAIT_S * 8)
        assert await dispatch_one() is True
    (row,) = await tasks_in(ROOM)
    assert row.status == "blocked" and row.note == dispatch_state.BLOCKED_NOTE
    assert await dispatch_one() is False


@uses_db
async def test_secret_in_title_is_redacted_in_post():
    await _open(title="".join(('деплой, пароль: hunter2hunter2 ', 'sk-abcde', 'fghijklm', 'nopqrstu', 'vwxyz123', '456')))
    await dispatch_one()
    (m,) = _dispatch_msgs(await messages_in(ROOM))
    assert "hunter2hunter2" not in m.body and "sk-abcdefghij" not in m.body


@uses_db
async def test_vera_claim_sends_no_taken_to_owner():
    await accept_voice_command(help_cmd(), x_internal_secret=SECRET)
    rec = Recorder()
    with patch.object(voice_step, "ask_brain", AsyncMock(return_value=answer())), \
         patch.object(voice_step, "save_event", AsyncMock()):
        await voice_step.process_one(rec, OWNER)
    rec.sent.clear()
    assert await dispatch_one() is True
    assert any(m.message_id.startswith("dispatch-help-") for m in await messages_in(ROOM))
    await _ack("help-vc-help1")
    assert await dispatch_one() is True

    assert await task_holder(ROOM, "help-vc-help1") == (None, "in_progress")
    assert await help_worker.track_help(rec, utc_naive_now()) == 0
    assert not any("Взял" in s for s in rec.sent)
    # После принятия держатель должен быть виден в состоянии, но не в Telegram.
    await handoff.accept(room=ROOM, task_id="help-vc-help1", agent="dot")
    assert await task_holder(ROOM, "help-vc-help1") == ("dot", "in_progress")
    later = utc_naive_now() + timedelta(seconds=1)
    await help_worker.track_help(rec, later)
    await help_worker.track_help(rec, later + timedelta(seconds=1))
    assert rec.sent == []
    from voice_help_kit import queue_row
    assert (await queue_row("vc-help1")).taken_by == "dot"


async def _offered(task_id: str = "T1") -> None:
    await _open(task_id)
    await dispatch_one()
    await _ack(task_id)
    assert await dispatch_one() is True


async def _events(task_id: str, kind: str) -> list:
    from vera_shared.room import task_progress
    return [e for e in await task_progress.history(room=ROOM, task_id=task_id,
                                                   since_id=None, limit=100)
            if e["kind"] == kind]


@uses_db
async def test_ack_without_accept_is_not_taken():
    await _offered()
    assert await task_holder(ROOM, "T1") == (None, "in_progress")
    assert len(await _events("T1", "handoff_offer")) == 1


@uses_db
async def test_claim_without_handoff_accept_is_not_taken():
    await _offered()
    await handoff.cancel(room=ROOM, task_id="T1", agent="vera", fencing_token=1)
    await tasks.release(room=ROOM, task_id="T1", agent="vera", fencing_token=1, status="open")
    await tasks.claim(room=ROOM, task_id="T1", agent="dot", lease_seconds=600)
    assert await task_holder(ROOM, "T1") == (None, "in_progress")


@uses_db
async def test_accepted_holder_is_taken_but_expired_lease_is_not():
    await _offered()
    await handoff.accept(room=ROOM, task_id="T1", agent="dot")
    assert await task_holder(ROOM, "T1") == ("dot", "in_progress")
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (ROOM, "T1"))
        row.lease_until = utc_naive_now() - timedelta(seconds=5)
    assert await task_holder(ROOM, "T1") == (None, "in_progress")


@uses_db
async def test_untrusted_held_task_is_never_offered():
    await _open()
    await ask_owner_once(ROOM, "T1")
    assert await dispatch_one() is False
    assert await _events("T1", "handoff_offer") == []
    assert await task_holder(ROOM, "T1") == (None, "open")


@uses_db
async def test_offer_not_accepted_in_time_is_cancelled_retried_then_blocked(clock):
    await _offered()
    for attempt in (2, 3):
        clock.advance(dispatch_state.RECEIPT_WAIT_S * 2 ** attempt + 1)
        assert await dispatch_one() is True  # снять предложение, пауза
        (row,) = await tasks_in(ROOM)
        assert row.pending_handoff_to is None and row.lease_holder == "vera"
        assert any(r["ref"] == f"dispatch_attempts: {attempt}" for r in row.refs)
        assert await dispatch_one() is False  # пауза: сразу не предлагаем
        clock.advance(dispatch_state.RECEIPT_WAIT_S * 2 ** attempt + 1)
        assert await dispatch_one() is True  # новое предложение
        (row,) = await tasks_in(ROOM)
        assert row.pending_handoff_to == "dot"
    clock.advance(dispatch_state.RECEIPT_WAIT_S + 1)
    assert await dispatch_one() is True
    (row,) = await tasks_in(ROOM)
    assert row.status == "blocked" and row.note == dispatch_state.OFFER_BLOCKED_NOTE
    assert len(_dispatch_msgs(await messages_in(ROOM))) == 1


@uses_db
async def test_declined_offer_stays_with_vera_and_retries():
    await _offered()
    await handoff.decline(room=ROOM, task_id="T1", agent="dot", reason="занят")
    assert await dispatch_one() is True
    (row,) = await tasks_in(ROOM)
    assert row.lease_holder == "vera" and row.pending_handoff_to is None
    assert await task_holder(ROOM, "T1") == (None, "in_progress")


@uses_db
async def test_restart_while_offer_pending_makes_single_offer():
    await _offered()
    for _ in range(3):  # «рестарты»: проходы с живым предложением
        assert await dispatch_one() is False
    async with get_session() as s:  # упали между offer и ref
        row = await s.get(RoomTaskRow, (ROOM, "T1"))
        row.refs = [r for r in row.refs if not r["ref"].startswith(
            "handoff_offered")]
    assert await dispatch_one() is True
    assert len(await _events("T1", "handoff_offer")) == 1
    assert len(_dispatch_msgs(await messages_in(ROOM))) == 1


@uses_db
async def test_accept_after_expiry_cancel_is_refused_by_fencing(clock):
    await _offered()
    clock.advance(dispatch_state.RECEIPT_WAIT_S * 2 + 1)
    await dispatch_one()  # предложение снято
    with pytest.raises(handoff.HandoffError):
        await handoff.accept(room=ROOM, task_id="T1", agent="dot")
    assert await task_holder(ROOM, "T1") == (None, "in_progress")


@uses_db
async def test_accept_before_lapse_wins_and_dispatcher_steps_aside(clock):
    await _offered()
    await handoff.accept(room=ROOM, task_id="T1", agent="dot")
    clock.advance(dispatch_state.RECEIPT_WAIT_S * 2)
    assert await dispatch_one() is False  # аренда у dot, vera не вмешивается
    (row,) = await tasks_in(ROOM)
    assert row.lease_holder == "dot" and row.fencing_token == 2


@pytest.mark.asyncio
async def test_voice_signal_during_pass_runs_next_pass_without_poll(monkeypatch):
    from bot_telegram import dispatch_wake

    ready = asyncio.Event()
    monkeypatch.setattr(dispatch_wake, "ready", ready)
    monkeypatch.setattr(dispatch_wake, "listen", asyncio.Event().wait)
    again = asyncio.Event()
    passes = 0

    async def dispatch():
        nonlocal passes
        passes += 1
        if passes == 1:
            ready.set()
        else:
            again.set()
        return False

    monkeypatch.setattr(dispatcher, "dispatch_one", dispatch)
    worker = asyncio.create_task(dispatcher.run_forever(OWNER))
    try:
        await asyncio.wait_for(again.wait(), timeout=1)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@uses_db
async def test_ready_receipt_and_new_card_both_progress_in_one_pass():
    await _open("T1")
    assert await dispatch_one()
    await _ack("T1")
    await _open("T2")
    assert await dispatch_one()
    assert [m.task_id for m in _dispatch_msgs(await messages_in(ROOM))] == ["T1", "T2"]
    first = next(row for row in await tasks_in(ROOM) if row.task_id == "T1")
    assert first.pending_handoff_to == "dot"
