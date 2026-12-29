"""Очередь выпуска: получатель и срок видны, просроченная карточка в «застряли», замечание сообщением возвращает её."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from dashboard.console import stuck
from sqlalchemy import delete, select, update
from test_office_broker_ci import (  # noqa: F401
    OWNER,
    PRINCIPAL,
    SHA,
    _card,
    _finish,
    _handed_in,
    _look,
    _messages,
    _ready,
    _time_is_up,
    env,
    github,
)
from test_office_broker_rework import _past  # noqa: F401
from test_office_self_pickup_broker import pickup  # noqa: F401
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import pm_lease_refusal
from vera_shared.office.executors import broker_ci, broker_release_queue
from vera_shared.office.executors.broker_release_queue import RemarkWatch
from vera_shared.office.executors.broker_return_state import AUTHOR_FIRST
from vera_shared.office.revision_snapshot import Snapshot
from vera_shared.office.routing.grants_service import set_project_grants
from vera_shared.room import release_queue, tasks
from vera_shared.room.attention import attention
from vera_shared.room.messages import post_message
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.room.owner_task_actions import snooze_by_owner
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
REMARK = "Нет теста на пустой список: добавьте его"


async def _grant(*principals: str) -> None:
    await set_project_grants(room="main", project="Office", principals=list(principals),
                             changed_by="owner", reason="тест")


async def _handed_in_earlier(db) -> None:
    """Часы SQLite идут по секундам: сдача должна быть заведомо раньше замечаний теста."""
    async with db() as s:
        await s.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.kind == "released").values(
            at=utc_naive_now() - timedelta(minutes=5)))
        await s.commit()


async def _queued(db, hub):
    """Сданная карточка с зелёным CI: запрос на выпуск ушёл, карточка в очереди."""
    ex, broker = await _handed_in(db)
    await _handed_in_earlier(db)
    hub.ci("success")
    await _look(hub)
    return ex, broker


async def _group(db, now) -> tuple[str, str]:
    row = await _card(db)
    item = SimpleNamespace(row=row, attention=attention(row, now))
    return stuck.bucket(item, {}, now), item.attention.label_ru


async def _remark(sender: str, text: str = REMARK, *, status: str = "request", to: str = PRINCIPAL,
                  number: int = 1) -> None:
    await post_message(room="main", message_id=f"remark:{number}", from_agent=sender, to_agent=to,
                       task_id="t1", status=status, body=text)


def test_the_queue_reason_names_the_owner_and_the_pr() -> None:
    row = SimpleNamespace(status="blocked", lease_holder=None, waiting_until=utc_naive_now(),
                          waiting_reason=release_queue.reason("claude-duet", "https://github.com/o/r/pull/7"))
    assert release_queue.queued(row) and release_queue.who(row) == "claude-duet"
    nobody = release_queue.reason(None, "https://github.com/o/r/pull/7", "не на связи. совсем")
    row.waiting_reason = nobody
    assert release_queue.who(row).startswith(release_queue.NOBODY) and "pull/7" in nobody
    row.lease_holder = "claude-duet"  # карточку взяли: очереди больше нет
    assert not release_queue.queued(row)


async def test_a_green_pr_is_queued_with_the_owner_and_a_due_time(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    card = await _card(sqlite_db)
    assert release_queue.queued(card) and release_queue.who(card) == OWNER
    assert timedelta(hours=1, minutes=55) < card.waiting_until - utc_naive_now() <= release_queue.RELEASE_DUE
    group, label = await _group(sqlite_db, utc_naive_now())
    assert group == "until" and OWNER in label


async def test_an_untaken_release_is_stuck_after_the_due_time(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    group, label = await _group(sqlite_db, utc_naive_now() + release_queue.RELEASE_DUE + timedelta(minutes=1))
    assert group == stuck.STUCK and "выпуск не взят" in label


async def test_a_release_without_a_live_owner_is_stuck_at_once(sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    async def nobody(_project) -> tuple[None, str]:
        return None, "Выпуск никому не передан: claude-duet сейчас не на связи"

    monkeypatch.setattr(broker_ci, "release_target", nobody)
    await _queued(sqlite_db, github)
    assert await _messages(sqlite_db) == []
    card = await _card(sqlite_db)
    assert release_queue.who(card).startswith(release_queue.NOBODY) and "не на связи" in card.waiting_reason
    assert (await _group(sqlite_db, utc_naive_now() + timedelta(seconds=1)))[0] == stuck.STUCK


async def test_a_taken_card_leaves_the_queue(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(
            status="in_progress", lease_holder=OWNER, lease_until=utc_naive_now() + timedelta(hours=1)))
        await s.commit()
    assert not release_queue.queued(await _card(sqlite_db))
    assert not release_queue.overdue(await _card(sqlite_db), utc_naive_now() + timedelta(days=1))


async def test_a_remark_message_returns_the_card_to_the_developer(sqlite_db, pickup, github) -> None:  # noqa: F811
    ex, broker = await _queued(sqlite_db, github)
    await _grant(PRINCIPAL, OWNER)
    await _remark(OWNER)
    await RemarkWatch().poke()
    card = await _card(sqlite_db)
    assert card.status == "open" and card.waiting_until is None and card.lease_holder is None
    assert OWNER in card.note and "вернулась разработчику" in card.note
    past = await _past(sqlite_db)
    assert past.rework and past.reworks == 1 and REMARK in past.remarks[-1] and past.author == PRINCIPAL
    assert past.refusal("broker-other", utc_naive_now()) == AUTHOR_FIRST
    await ex.tick()
    again = broker.submitted[1]
    assert REMARK in again.prompt and "замечания проверяющего пришли сообщением" in again.prompt
    assert "CI исходного PR красный" not in again.prompt


async def test_the_same_message_is_not_a_second_return(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    await _grant(PRINCIPAL, OWNER)
    await _remark(OWNER)
    await RemarkWatch().poke()
    await RemarkWatch().poke()
    assert (await _past(sqlite_db)).reworks == 1


@pytest.mark.parametrize(("sender", "status", "to"), [
    ("stranger", "request", PRINCIPAL),  # нет допуска к проекту: права не расширяются
    (OWNER, "info", PRINCIPAL),  # справка, а не просьба
    (OWNER, "request", "claude-other"),  # адресовано не разработчику
    (PRINCIPAL, "request", PRINCIPAL),  # запись самого серверного исполнителя
], ids=["no_access", "info", "other_addressee", "broker"])
async def test_other_messages_do_not_return_the_card(sqlite_db, pickup, github, sender, status, to) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    await _grant(PRINCIPAL, OWNER)
    await _remark(sender, status=status, to=to)
    await RemarkWatch().poke()
    card = await _card(sqlite_db)
    assert card.status == "blocked" and release_queue.queued(card)
    assert not (await _past(sqlite_db)).rework


async def test_a_return_note_from_a_person_works_without_an_address(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    await _grant(PRINCIPAL, OWNER)
    await _remark(OWNER, f"Возврат на доработку: {REMARK}", status="info", to=None)
    await RemarkWatch().poke()
    assert (await _card(sqlite_db)).status == "open"


async def _hold(sqlite_db, kind: str) -> None:
    """Блок владельца: пауза (отдельное событие, статус не меняет) или открытый вопрос."""
    if kind == "pause":
        await pause_by_owner(room="main", task_id="t1", reason="пауза владельца")
        return
    if kind == "snooze":
        await snooze_by_owner(room="main", task_id="t1", reason="отложено владельцем")
        return
    async with sqlite_db() as s:
        s.add(RoomTaskQuestionRow(room="main", task_id="t1", asked_by=PRINCIPAL, question="?", status="open"))
        await s.commit()


async def _handoff(sqlite_db, kind: str) -> None:
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(
            **({"recovery_hold": True} if kind == "recovery" else {"pending_handoff_to": OWNER})))
        await s.commit()


@pytest.mark.parametrize("receiver", [True, False])
@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("kind", ["pause", "question", "snooze", "recovery", "handoff"])
async def test_a_held_card_keeps_its_ci_wait_and_asks_nobody(
        sqlite_db, pickup, github, monkeypatch, kind, late, receiver) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    hold = _handoff if kind in ("recovery", "handoff") else _hold

    async def nobody(_project) -> tuple[None, str]:
        return None, "Выпуск никому не передан"

    target = broker_ci.release_target if receiver else nobody
    monkeypatch.setattr(broker_ci, "release_target", target)

    async def held_meanwhile(project):
        await hold(sqlite_db, kind)
        return await target(project)

    if late:
        monkeypatch.setattr(broker_ci, "release_target", held_meanwhile)
    else:
        await hold(sqlite_db, kind)
    before = await _card(sqlite_db)
    github.ci("success")
    await _look(github)
    card = await _card(sqlite_db)
    assert not release_queue.queued(card) and not await _requests(sqlite_db)
    assert (card.status, card.waiting_until, card.note) == ("blocked", before.waiting_until, before.note)
    assert card.waiting_until is not None


@pytest.mark.parametrize("kind", ["pause", "question", "snooze", "recovery", "handoff"])
async def test_a_remark_does_not_move_a_held_card(sqlite_db, pickup, github, kind) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    await _grant(PRINCIPAL, OWNER)
    await _handed_in_earlier(sqlite_db)
    await _remark(OWNER)
    await (_handoff if kind in ("recovery", "handoff") else _hold)(sqlite_db, kind)
    before = await _card(sqlite_db)
    github.ci("success")
    await _look(github)
    card = await _card(sqlite_db)
    assert (card.status, card.waiting_until, card.note) == ("blocked", before.waiting_until, before.note)
    assert not (await _past(sqlite_db)).rework and not await _requests(sqlite_db)


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("kind", ["question", "snooze", "recovery"])
async def test_a_held_card_outlives_the_ci_deadline(sqlite_db, pickup, github, monkeypatch, kind, late) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    await _time_is_up(sqlite_db)
    hold = _handoff if kind == "recovery" else _hold
    target = broker_ci.release_target

    async def held_meanwhile(project):
        await hold(sqlite_db, kind)
        return await target(project)

    if late:
        monkeypatch.setattr(broker_ci, "release_target", held_meanwhile)
    else:
        await hold(sqlite_db, kind)
    before = await _card(sqlite_db)
    await _look(github)  # завершённого прогона нет, срок ожидания вышел
    card = await _card(sqlite_db)
    assert not await _requests(sqlite_db)
    assert (card.waiting_until, card.waiting_reason) == (before.waiting_until, before.waiting_reason)
    assert card.waiting_until is not None


async def test_an_answered_question_lets_the_green_pr_into_the_queue(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    await _hold(sqlite_db, "question")
    github.ci("success")
    await _look(github)
    assert not await _requests(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(delete(RoomTaskQuestionRow))
        await s.commit()
    await _look(github)
    assert release_queue.queued(await _card(sqlite_db)) and len(await _requests(sqlite_db)) == 1


@pytest.mark.parametrize("kind", ["pause", "question", "snooze"])
async def test_an_owner_block_after_entry_stops_the_remark_return(sqlite_db, pickup, github, kind) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    await _grant(PRINCIPAL, OWNER)
    await _hold(sqlite_db, kind)
    before = await _card(sqlite_db)
    await _remark(OWNER)
    await RemarkWatch().poke()
    card = await _card(sqlite_db)
    assert card.status == "blocked" and card.waiting_until == before.waiting_until
    assert card.waiting_reason == before.waiting_reason and card.note == before.note
    assert not (await _past(sqlite_db)).rework


async def test_the_office_loop_returns_remarks_through_the_ci_pass(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    await _grant(PRINCIPAL, OWNER)
    await _remark(OWNER)
    await _look(github)
    assert (await _card(sqlite_db)).status == "open"


# ── решение проверяющего на GitHub ─────────────────────────────────────


BLOCKED = "VERDICT: BLOCK\nНет реализации, только описание"


def _review(body: str = BLOCKED, sha: str = SHA, **more) -> dict:
    return {"body": body, "commit_id": sha, "state": "COMMENTED", "author_association": "OWNER", **more}


async def _snapshot(db, review: str, sha: str = SHA, state: str = "open") -> None:
    now = utc_naive_now()
    async with db() as s:
        s.add(Snapshot(repo="muai", number=833, attempted=now, checked=now, facts={
            "sha": sha, "review": review, "state": state}))
        await s.commit()


async def _poke(*reviews: dict, status: int = 200, live_state: str = "open", live_sha: str = SHA) -> list[str]:
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        body = list(reviews) if request.url.path.endswith("/reviews") else {
            "state": live_state, "head": {"sha": live_sha},
        }
        return httpx.Response(status, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        await RemarkWatch().poke(client)
    return asked


async def _strand(db) -> None:
    """Карточка сдана раньше, чем появилась очередь: ожидания нет, её никто не ведёт."""
    async with db() as s:
        await s.execute(update(RoomTaskRow).values(waiting_until=None, waiting_reason=None))
        await s.execute(delete(RoomTaskEventRow).where(
            RoomTaskEventRow.data["action"].as_string() == "release_queued"))
        await s.commit()


@pytest.mark.parametrize("stranded", [False, True], ids=["queued", "stranded"])
async def test_a_block_on_github_returns_the_card_with_its_text(sqlite_db, pickup, github, stranded) -> None:  # noqa: F811
    ex, broker = await _queued(sqlite_db, github)
    if stranded:
        await _strand(sqlite_db)
    await _snapshot(sqlite_db, "block")
    assert await _poke(_review()) == ["/repos/zapleoceo/muai/pulls/833/reviews", "/repos/zapleoceo/muai/pulls/833"]
    card = await _card(sqlite_db)
    assert card.status == "open" and "остановил PR на GitHub" in card.note
    past = await _past(sqlite_db)
    assert past.reworks == 1 and "Нет реализации" in past.remarks[-1]
    assert await _poke(_review()) == []  # второго возврата нет
    await ex.tick()
    assert "Нет реализации" in broker.submitted[1].prompt


@pytest.mark.parametrize(("review", "sha", "reviews", "status"), [
    ("pass", SHA, [_review("VERDICT: PASS")], 200),
    ("block", "e" * 40, [_review()], 200),  # снимок другой версии
    ("block", SHA, [_review(), _review("VERDICT: PASS")], 200),  # решение уже изменили
    ("block", SHA, [_review(author_association="NONE")], 200),  # посторонний
    ("block", SHA, [_review("Старый BLOCK исправлен")], 200),  # обычный комментарий
    ("block", SHA, [], 502),
], ids=["pass", "other_sha", "changed", "outsider", "comment", "no_answer"])
async def test_other_github_answers_leave_the_card(
        sqlite_db, pickup, github, review, sha, reviews, status) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    await _snapshot(sqlite_db, review, sha)
    await _poke(*reviews, status=status)
    assert release_queue.queued(await _card(sqlite_db))


@pytest.mark.parametrize("state", ["merged", "closed", "other"])
async def test_a_finished_pull_request_is_not_reworked(sqlite_db, pickup, github, state) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    await _strand(sqlite_db)
    await _snapshot(sqlite_db, "block", state=state)
    assert await _poke(_review()) == []
    assert (await _card(sqlite_db)).status == "blocked"


@pytest.mark.parametrize(("state", "head"), [("closed", SHA), ("open", "e" * 40)], ids=["closed", "moved"])
async def test_live_pr_state_overrules_a_cached_block(sqlite_db, pickup, github, state, head) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    await _snapshot(sqlite_db, "block")
    await _poke(_review(), live_state=state, live_sha=head)
    assert release_queue.queued(await _card(sqlite_db))


async def test_github_review_does_not_revert_a_new_hand_in(sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    await _snapshot(sqlite_db, "block")

    async def newer_hand_in(*_args):
        async with sqlite_db() as s:
            ev = RoomTaskEventRow
            last = await s.scalar(select(ev).where(ev.kind == "released").order_by(ev.id.desc()).limit(1))
            await record_event(s, room="main", task_id="t1", kind="released", agent=last.agent,
                               fencing_token=last.fencing_token, text=last.text, data=last.data)
            await s.commit()
        return BLOCKED

    monkeypatch.setattr(broker_release_queue, "block_remarks", newer_hand_in)
    await _poke(_review())
    assert release_queue.queued(await _card(sqlite_db))


async def test_a_card_another_agent_blocked_stays_blocked(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    await _strand(sqlite_db)
    await _grant(PRINCIPAL, OWNER)
    await _snapshot(sqlite_db, "block")
    async with sqlite_db() as s:
        await record_event(s, room="main", task_id="t1", kind="released", agent=OWNER, text="жду решения",
                           data={"status": "blocked"})
        await s.commit()
    await _remark(OWNER)
    assert await _poke(_review()) == []
    assert (await _card(sqlite_db)).status == "blocked"


async def test_a_block_over_the_limit_calls_the_coordinator_once(
        sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    await _snapshot(sqlite_db, "block")
    monkeypatch.setattr(broker_release_queue, "REWORK_LIMIT", 0)
    await _poke(_review())
    await _poke(_review())
    alerts = [m for m in await _messages(sqlite_db) if m.message_id.startswith("broker-reworks:")]
    assert len(alerts) == 1 and (await _card(sqlite_db)).status == "blocked"


async def test_the_release_owner_takes_a_card_briefed_for_the_developer(
        sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    monkeypatch.setattr(pm_lease_refusal.pm_owner_choice, "policy_for", AsyncMock(return_value={"stage": "issued"}))
    monkeypatch.setattr(pm_lease_refusal.pm_owner_choice, "selected_target", lambda *_: (PRINCIPAL, "Developer"))
    with pytest.raises(TaskBusy):
        await tasks.claim(room="main", task_id="t1", agent="dot", lease_seconds=600)
    await tasks.claim(room="main", task_id="t1", agent=OWNER, lease_seconds=600)
    assert (await _card(sqlite_db)).lease_holder == OWNER


async def test_the_coordinator_is_called_after_the_card_is_unlocked(
        sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    """Сообщение берёт строку карточки: под своим же замком в Postgres оно не записалось бы никогда."""
    await _queued(sqlite_db, github)
    await _grant(PRINCIPAL, OWNER)
    await _remark(OWNER)
    monkeypatch.setattr(broker_release_queue, "REWORK_LIMIT", 0)
    session, opened, held = broker_release_queue.get_session, [], []

    @asynccontextmanager
    async def counted():
        async with session() as s:
            opened.append(s)
            try:
                yield s
            finally:
                opened.remove(s)

    async def alert(*_, **__) -> bool:
        held.append(len(opened))
        return True

    monkeypatch.setattr(broker_release_queue, "get_session", counted)
    monkeypatch.setattr(broker_release_queue, "post_alert", alert)
    await RemarkWatch().poke()
    assert held == [0]


async def test_a_red_ci_carries_the_remark_written_meanwhile(
        sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    async def report(*_) -> str:
        return "x" * 1900

    monkeypatch.setattr(broker_ci, "failures", report)
    ex, broker = await _handed_in(sqlite_db)
    await _grant(PRINCIPAL, OWNER)
    await _handed_in_earlier(sqlite_db)
    await _remark(OWNER)
    github.ci("failure")
    await _look(github)
    past = await _past(sqlite_db)
    assert past.reworks == 1 and "x" * 1900 in past.remarks[0]
    await ex.tick()
    assert REMARK in broker.submitted[-1].prompt  # длинный отчёт CI не вытеснил замечание


async def _requests(db) -> list[str]:
    async with db() as s:
        return list(await s.scalars(select(RoomMessageRow.message_id).where(
            RoomMessageRow.message_id.startswith("office-release:"))))


async def test_a_remark_written_during_ci_returns_the_card(sqlite_db, pickup, github) -> None:  # noqa: F811
    ex, broker = await _handed_in(sqlite_db)
    await _grant(PRINCIPAL, OWNER)
    await _handed_in_earlier(sqlite_db)
    await _remark(OWNER)
    await RemarkWatch().poke()
    assert (await _card(sqlite_db)).status == "blocked"  # CI ещё идёт
    github.ci("success")
    await _look(github)
    assert (await _card(sqlite_db)).status == "open"
    assert REMARK in (await _past(sqlite_db)).remarks[-1]
    assert not await _requests(sqlite_db)


async def test_a_remark_that_beats_the_request_cancels_it(sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    await _grant(PRINCIPAL, OWNER)
    await _handed_in_earlier(sqlite_db)
    target = broker_ci.release_target

    async def late(project):
        await _remark(OWNER)
        return await target(project)

    monkeypatch.setattr(broker_ci, "release_target", late)
    github.ci("success")
    await _look(github)
    row = await _card(sqlite_db)
    assert row.status == "blocked" and not release_queue.queued(row) and not await _requests(sqlite_db)
    monkeypatch.setattr(broker_ci, "release_target", target)
    await _look(github)
    assert (await _card(sqlite_db)).status == "open" and not await _requests(sqlite_db)


async def test_a_fixed_remark_does_not_return_the_next_hand_in(sqlite_db, pickup, github) -> None:  # noqa: F811
    ex, broker = await _queued(sqlite_db, github)
    await _grant(PRINCIPAL, OWNER)
    await _remark(OWNER)
    await RemarkWatch().poke()
    async with sqlite_db() as s:  # часы SQLite идут по секундам: замечание заведомо раньше второй сдачи
        await s.execute(update(RoomMessageRow).where(RoomMessageRow.message_id == "remark:1").values(
            created_at=utc_naive_now() - timedelta(minutes=1)))
        await s.commit()
    await ex.tick()
    await _finish(ex, broker, 102)
    async with sqlite_db() as s:  # вторая сдача в очередь не встала
        await s.execute(update(RoomTaskRow).values(waiting_until=None, waiting_reason=None))
        await s.commit()
    assert (await _card(sqlite_db)).status == "blocked"
    await RemarkWatch().poke()
    assert (await _card(sqlite_db)).status == "blocked" and (await _past(sqlite_db)).reworks == 1


async def test_a_remark_reaches_a_stranded_card_and_an_old_one_does_not(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _queued(sqlite_db, github)
    await _grant(PRINCIPAL, OWNER)
    await _strand(sqlite_db)
    await _remark(OWNER, number=1)
    async with sqlite_db() as s:
        await s.execute(update(RoomMessageRow).where(RoomMessageRow.message_id == "remark:1").values(
            created_at=utc_naive_now() - timedelta(days=1)))
        await s.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.kind == "released").values(
            at=utc_naive_now() - timedelta(hours=1)))
        await s.commit()
    await RemarkWatch().poke()
    assert (await _card(sqlite_db)).status == "blocked"
    await _remark(OWNER, f"Возврат на доработку: {REMARK}", to="PM", number=2)
    await RemarkWatch().poke()
    assert (await _card(sqlite_db)).status == "open"
