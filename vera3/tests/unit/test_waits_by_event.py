"""Ожидание кончается вместе с событием, а не по старому сроку, и только если связь с событием доказана."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard.pm_self_pickup import free_ready_cards
from dashboard.pm_supervision import reconcile_office
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import (
    owner_actions,
    questions,
    queue_list,
    task_progress,
    task_queue,
    task_wait,
    tasks,
    watchdog,
)
from vera_shared.room.owner_task_actions import snooze_by_owner
from vera_shared.room.privacy import reading_as
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
R, DEP, CARD, OLD = "main", "dep-new-20261223", "waiter-20261222", "dep-old-20261201"
DAY = 86_400
WHO = {"room": R, "agent": "claude"}


async def held(key: str, project: str = "muai", **fields) -> None:
    await tasks.open_task(room=R, task_id=key, agent="dot", title=key, paths=None, project=project,
                          auto_pickup=True, next_action="do", responsible="dot")
    await tasks.claim(task_id=key, lease_seconds=600 if key == CARD else 14_400, **WHO)
    await change(key, **fields)


async def change(key: str, **fields) -> None:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (R, key))
        for name, value in fields.items():
            setattr(row, name, value)


async def card(key: str = CARD) -> RoomTaskRow:
    async with get_session() as s:
        return await s.get(RoomTaskRow, (R, key))


async def wait(reason: str = f"depends_on={DEP}", **kw) -> dict:
    return await task_wait.wait(task_id=CARD, fencing_token=1, until_seconds=DAY, reason=reason, **WHO, **kw)


async def finish(key: str = DEP) -> None:
    await tasks.release(task_id=key, fencing_token=1, status="done", **WHO)


async def later() -> list[str]:
    """Проход сторожа, когда аренда ждущей карточки уже кончилась, а срок ожидания ещё далеко."""
    now = utc_naive_now() + timedelta(minutes=30)
    await watchdog.run_once(now)
    return await reconcile_office(now)


async def returns() -> int:
    async with get_session() as s:
        found = await s.scalars(select(RoomTaskEventRow.data).where(
            RoomTaskEventRow.task_id == CARD, RoomTaskEventRow.kind == "watchdog_action"))
        return sum((data or {}).get("action") == "pm_requeue" for data in found)


@pytest.mark.parametrize("project", ["muai", "Vera"])
@pytest.mark.parametrize("reason", [f"depends_on={DEP}", f"depends_on={DEP}, потом соберу отчёт"])
async def test_finished_card_ends_the_wait_once(sqlite_db, project, reason):
    await held(DEP)
    await held(CARD, project, depends_on=[DEP])
    await wait(reason)
    await later()
    assert (await card()).waiting_until  # рано: зависимость ещё в работе
    await finish()
    await later()
    row = await card()
    assert (row.status, row.lease_holder, row.waiting_until, row.waiting_reason) == ("open", None, None, None)
    await later()
    assert await returns() == 1


async def test_blocked_card_with_a_named_dependency_does_not_wait_for_its_timer(sqlite_db):
    await held(DEP)
    await held(CARD, depends_on=[DEP])
    await wait()
    await task_progress.set_state(task_id=CARD, fencing_token=1, state="blocked",
                                  reason=f"depends_on={DEP}", **WHO)
    await finish()
    await later()
    assert (await card()).status == "open"


async def test_live_lease_keeps_the_wait(sqlite_db):
    await held(DEP)
    await held(CARD, depends_on=[DEP])
    await wait()
    await finish()
    await reconcile_office(utc_naive_now() + timedelta(minutes=1))
    row = await card()
    assert row.lease_holder == "claude" and row.waiting_until


@pytest.mark.parametrize(("reason", "owner"), [
    (f"ждём ручную проверку доступа, не карточку {DEP}", None),
    (f"жду {DEP}", None),
    (f"после {DEP} нужен отдельный доступ к серверу", None),
    (f"не depends_on={DEP}", None),
    (f"доступ и depends_on={DEP}", None),
    (f"depends_on = {DEP}", None),
    (f"Depends_on={DEP}", None),
    (f"depends_on={DEP}.", None),
    (f"depends_on={DEP} depends_on=unknown-1", None),
    (f"depends_on={DEP} и ещё depends_on={OLD}", None),
    (f"depends_on={DEP} question=1", None),
    (f"{DEP} не мешает, жду окно в среду", None),
    ("результат соседа", DEP),
])
async def test_a_card_without_the_exact_mark_waits_for_its_time(sqlite_db, reason, owner):
    """Номер в тексте бывает пояснением, отрицанием или одним из условий: это не доказательство."""
    await held(DEP)
    await held(CARD, depends_on=[DEP])
    until = (await wait(reason, decision_owner=owner))["waiting_until"]
    await finish()
    await later()
    row = await card()
    assert row.waiting_until and row.waiting_until.isoformat()[:19] == str(until)[:19].replace(" ", "T")
    assert row.waiting_reason == reason and not await returns()


async def test_every_marked_card_has_to_be_done(sqlite_db):
    await held(DEP)
    await held(OLD)
    await held(CARD, depends_on=[DEP, OLD])
    await wait(f"depends_on={DEP}, depends_on={OLD}")
    await finish()
    await later()
    assert (await card()).waiting_until and not await returns()
    await finish(OLD)
    await later()
    assert (await card()).status == "open" and await returns() == 1


@pytest.mark.parametrize("case", ["other_reason", "finished_before", "cancelled", "personal", "work", "jira",
                                  "pause", "owner_pause", "snooze", "question", "agent_question", "hold", "review", "other_open",
                                  "other_lease", "other_text"])
async def test_nothing_else_ends_the_wait(sqlite_db, case):
    await held(DEP)
    await held(OLD)
    await held(CARD, depends_on=[DEP])
    if case == "finished_before":
        await finish()
    if case.endswith("question"):
        await questions.ask(task_id=CARD, fencing_token=1, question="Какой формат даты?", **WHO)
    await wait("жду окно выкладки" if case == "other_reason" else f"depends_on={DEP}")
    if case == "cancelled":
        await change(DEP, status="cancelled")
    elif case != "finished_before":
        await finish()
    fields = {"personal": {"personal": True}, "work": {"project": "itstep"}, "pause": {"priority": 3},
              "jira": {"refs": [{"kind": "jira", "ref": "X-1"}]}, "hold": {"recovery_hold": True},
              "other_open": {"depends_on": [DEP, OLD]}, "other_lease": {"fencing_token": 2},
              "other_text": {"waiting_reason": f"depends_on={DEP}, доступ"}, "agent_question": {"status": "in_progress"}}
    await change(CARD, **fields.get(case, {}))
    if case == "owner_pause":
        await owner_actions.pause_by_owner(room=R, task_id=CARD, reason="r")
    if case == "snooze":
        await snooze_by_owner(room=R, task_id=CARD, reason="r", span=timedelta(days=2))
    if case == "review":
        await task_progress.set_state(task_id=CARD, fencing_token=1, state="review", reason="r", **WHO)
    await later()
    assert (await card()).waiting_until and not await returns()


async def ask(question: str) -> int:
    return (await questions.ask(task_id=CARD, fencing_token=1, question=question, **WHO))["qid"]


async def answer(qid: int) -> None:
    await change(CARD, lease_until=utc_naive_now() - timedelta(seconds=1))
    assert (await questions.answer(room=R, task_id=CARD, qid=qid, text="Первый"))[1]


async def picked() -> str | None:
    found = await task_queue.next_task(room=R, agent="codex", project=None, lease_seconds=60,
                                       session=None, account=None)
    return found and found["task_id"]


@pytest.mark.parametrize("second", [False, True])
async def test_answer_ends_the_wait_that_marks_its_question(sqlite_db, second):
    await held(CARD)
    qid = await ask("Какой?")
    other = await ask("Когда?") if second else None
    await wait(f"question={qid}")
    await answer(qid)
    if other:
        assert (await card()).waiting_until  # второй вопрос ещё открыт
        await answer(other)
    assert not (await card()).waiting_until
    assert await picked() == CARD


async def test_answer_to_the_second_question_keeps_an_external_wait(sqlite_db):
    """Первый вопрос отвечен до ожидания и к нему не относится: срок остаётся, карточку никто не берёт."""
    await held(CARD)
    first = await ask("Какой?")
    await questions.answer(room=R, task_id=CARD, qid=first, text="Первый")
    second = await ask("Когда?")
    await wait("жду доступ к серверу")
    before = await card()
    await answer(second)
    row = await card()
    assert (row.waiting_until, row.waiting_reason) == (before.waiting_until, before.waiting_reason)
    assert await picked() is None


async def test_answer_keeps_the_build_awaited_after_the_question(sqlite_db):
    await held(CARD)
    qid = await ask("Какой?")
    await wait("жду сборку")
    await answer(qid)
    assert (await card()).waiting_reason == "жду сборку" and await picked() is None


async def test_answered_card_outside_self_pickup_is_left_to_the_pm(sqlite_db):
    """Ответ пришёл при живой аренде. Молча вернуть карточку после её конца можно только там, где берут сами."""
    await held(CARD, "Vera")
    qid = await ask("Какой?")
    await wait("жду сборку")
    await questions.answer(room=R, task_id=CARD, qid=qid, text="Первый")
    await change(CARD, lease_until=utc_naive_now() - timedelta(seconds=1))
    assert await free_ready_cards(utc_naive_now()) == []
    assert (await card()).lease_holder == "claude"


@pytest.mark.parametrize("case", ["no_mark", "other_question", "answered_before", "asked_after", "other_lease",
                                  "negation", "two_questions", "other_reason", "decision_owner", "foreign"])
async def test_answer_without_a_proven_link_keeps_the_wait(sqlite_db, case):
    await held(CARD)
    first = await ask("Какой?")
    if case == "answered_before":
        await questions.answer(room=R, task_id=CARD, qid=first, text="Первый")
        second = await ask("Когда?")
    if case == "foreign":
        await held(DEP)
        first = (await questions.ask(task_id=DEP, fencing_token=1, question="?", **WHO))["qid"]
        await questions.answer(room=R, task_id=DEP, qid=first, text="Да")
        second = await questions.ask(task_id=CARD, fencing_token=1, question="Какой?", **WHO)
        second = second["qid"]
    asked = first + 1 if case in ("other_question", "asked_after") else first
    await wait({"no_mark": "жду ответа", "negation": f"не question={first}",
                "two_questions": f"question={first} question={first + 1}"}.get(case, f"question={asked}"),
               decision_owner="ci" if case == "decision_owner" else None)
    if case == "other_lease":
        await change(CARD, fencing_token=2)
    if case == "other_reason":
        await change(CARD, waiting_reason=f"question={first}, доступ")
    if case == "asked_after":
        await answer(first)
        await change(CARD, lease_holder="claude", lease_until=utc_naive_now() + timedelta(hours=1))
        assert await ask("Когда?") == asked
        await answer(asked)
    else:
        await answer(second if case in ("answered_before", "foreign") else first)
    assert (await card()).waiting_until


async def test_waiting_card_is_not_listed_as_free(sqlite_db):
    await held(CARD)
    await wait()
    await change(CARD, lease_until=utc_naive_now() - timedelta(seconds=1))

    async def keys(queue):
        return [t["task_id"] for t in await queue_list.list_tasks(room=R, status=None, limit=9, queue=queue)]

    assert await keys("open") == [CARD] and await keys("unclaimed") == []
    await change(CARD, waiting_until=utc_naive_now() - timedelta(seconds=1))
    assert await keys("unclaimed") == [CARD]


@pytest.mark.parametrize("report", ["progress", "note"])
async def test_report_says_that_it_ended_the_wait(sqlite_db, report):
    await held(CARD)
    await wait()

    async def send():
        if report == "note":
            return await tasks.update(task_id=CARD, fencing_token=1, note="шаг", **WHO)
        return await task_progress.progress(task_id=CARD, fencing_token=1, result="шаг", **WHO)

    assert "сняла ожидание" in (await send())["wait_hint"]
    assert "wait_hint" not in await send()


async def test_hint_tells_how_to_write_the_mark(sqlite_db):
    await held(DEP)
    await held(CARD)
    assert f"depends_on={DEP}" in (await wait(f"жду {DEP}."))["wait_hint"]
    assert f"depends_on={DEP}" in (await wait("результат", decision_owner=DEP))["wait_hint"]
    assert f"Метка называет {DEP}" in (await wait())["wait_hint"]
    await change(CARD, depends_on=[DEP])
    assert "wait_hint" not in await wait()
    assert "wait_hint" not in await wait("жду сборку")
    await finish()
    assert "уже закончена" in (await wait())["wait_hint"]
    qid = await ask("Какой?")
    assert f"question={qid}" in (await wait("жду ответа"))["wait_hint"]
    assert "wait_hint" not in await wait(f"question={qid}")
    await change(DEP, personal=True, status="in_progress")
    with reading_as(False):
        assert DEP not in (await wait(f"жду {DEP}"))["wait_hint"]


@pytest.mark.parametrize("expired", [False, True])
async def test_claim_milestone_requires_a_real_lease_and_wakes_once(sqlite_db, expired):
    await held(CARD)
    await tasks.open_task(room=R, task_id=DEP, agent="dot", project="muai", title=DEP,
                          paths=None, responsible="claude", auto_pickup=True, next_action="do")
    await wait(f"claimed={DEP}")
    now = utc_naive_now() + timedelta(minutes=11 if expired else 1)
    assert not await free_ready_cards(now)
    assert (await card()).waiting_until
    await tasks.claim(task_id=DEP, lease_seconds=14400, **WHO)
    assert await free_ready_cards(now) == [CARD]
    assert not await free_ready_cards(now)
    row = await card()
    assert not row.waiting_until and not row.waiting_reason
    if expired:
        assert row.status == "open" and row.lease_holder is None
    else:
        assert row.status == "in_progress" and row.lease_holder == "claude"
        assert row.fencing_token == 1 and row.next_checkpoint_at <= row.lease_until


@pytest.mark.parametrize("case", ["paused", "hold", "new_lease", "pending", "expired", "prose"])
async def test_claim_wait_safeguards(sqlite_db, case):
    await held(DEP)
    await held(CARD)
    await wait(("See " if case == "prose" else "") + f"claimed={DEP}")
    now = utc_naive_now() + timedelta(minutes=1)
    if case == "paused":
        await change(CARD, waiting_decision_owner="owner")
    if case == "hold":
        await change(CARD, recovery_hold=True)
    if case == "new_lease":
        await change(CARD, fencing_token=2)
    if case == "pending":
        await change(CARD, pending_handoff_to="other")
    if case == "expired":
        await change(DEP, lease_until=now)
    assert not await free_ready_cards(now)
    assert (await card()).waiting_until


async def test_claim_wait_cannot_target_personal_or_self(sqlite_db):
    await held(CARD)
    await held(DEP, personal=True)
    for key in (CARD, DEP):
        with pytest.raises(ValueError, match="visible active"):
            await wait(f"claimed={key}")
    assert not (await card()).waiting_until


@pytest.mark.parametrize("kind", ["qa_passed", "qa_deployed"])
@pytest.mark.parametrize("expired", [False, True])
async def test_claim_notice_does_not_requeue_review(sqlite_db, kind, expired):
    from vera_shared.room.review_guard import under_review
    from vera_shared.room.task_events import record_event

    await held(DEP)
    await held(CARD)
    async with get_session() as db:
        await record_event(db, room=R, task_id=CARD, kind=kind, agent="office-qa",
                           source_kind="service", fencing_token=1)
    await wait(f"claimed={DEP}")
    now = utc_naive_now() + timedelta(minutes=11 if expired else 1)
    assert await free_ready_cards(now) == ([] if expired else [CARD])
    assert not await free_ready_cards(now)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (R, CARD))
        assert await under_review(db, row)
        assert row.status == "in_progress" and row.lease_holder == "claude"
        assert bool(row.waiting_until) == expired and row.fencing_token == 1


async def test_claim_wait_canonical_whitespace_and_target_reconnect(sqlite_db):
    from vera_shared.room.lease_instances import register_instance

    await held(CARD)
    await tasks.open_task(room=R, task_id=DEP, agent="dot", project="muai", title=DEP,
                          paths=None, responsible="claude", auto_pickup=True, next_action="do")
    await wait(f"  claimed={DEP}  ")
    assert (await card()).waiting_reason == f"claimed={DEP}"
    session = await register_instance(principal="claude", label="test")
    for i in range(2):
        if i:
            session = await register_instance(principal="claude", resume=session["instance"])
        await tasks.claim(task_id=DEP, lease_seconds=3600, instance=session["instance"], **WHO)
    assert (await card(DEP)).fencing_token == 2
    assert await free_ready_cards(utc_naive_now()) == [CARD]
    assert not (await card()).waiting_until


async def test_claim_wait_filters_other_modes_before_selecting_evidence(sqlite_db):
    from vera_shared.room.task_events import record_event

    await held(CARD)
    await held(DEP)
    await wait(f"claimed={DEP}")
    await change(DEP, fencing_token=2, holder_instance="live", holder_epoch=2)

    async def write(mode):
        async with get_session() as db:
            await record_event(db, room=R, task_id=DEP, agent="claude", kind="rebind",
                               fencing_token=2, data={"mode": mode, "from_instance": "live",
                                                      "to_instance": "live", "epoch": 2})

    await write("renewed")
    assert not await free_ready_cards(utc_naive_now())
    await write("rebind")
    await write("renewed")
    assert await free_ready_cards(utc_naive_now()) == [CARD]
    assert not await free_ready_cards(utc_naive_now())
