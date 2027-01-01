# ruff: noqa: F811 — pytest finds the imported fixture by the name of the argument
"""A released card waits for an outside fact: no repeated question, no second developer, no closing without the fact."""
from datetime import timedelta

import pytest
from dashboard import pm_supervision, watchdog_blocked
from dashboard.console import pm_blocks, pm_withdraw
from dashboard.console.department import roles
from sqlalchemy import func, select
from test_pm_blocks import (  # noqa: F401 — the fixture
    _block,
    _event,
    _finish,
    _questions,
    _released,
    _reply,
    _row,
    _run,
    _sent,
    engine,
)
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskEventRow,
    RoomTaskRow,
)
from vera_shared.office import external_wait
from vera_shared.room import messages, questions, tasks, watchdog
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
LOGIN = "вход codex-cloud подтверждён в хабе"
CHECK = "обезличенный итог проверки чека после дневного прохода"
METHOD = "Способ уже определён. Это ответ о способе, вход ещё не состоялся. Ждать факт."


async def _wait(engine, text=LOGIN, who="dot"):
    await _finish(await _run(await _event(engine), _reply("wait", who, text)))


async def _post(body, key="t", *, ident="fact", by="dot", session="DOT"):
    await messages.post_message(room="main", message_id=ident, from_agent=by, from_session=session, body=body,
                                task_id=key, status="done", to_agent="pm")


async def _to_dot():
    async with get_session() as db:
        return list(await db.scalars(select(RoomMessageRow.body).where(
            RoomMessageRow.from_agent == "pm", RoomMessageRow.to_agent == "dot").order_by(RoomMessageRow.id)))


async def _returns():
    async with get_session() as db:
        return await db.scalar(select(func.count()).select_from(RoomTaskEventRow).where(
            RoomTaskEventRow.data["action"].as_string() == "pm_requeue"))


async def _watch(hours):
    """Every pass that could hand the card out, later than any deadline of the wait."""
    for hour in hours:
        now = utc_naive_now() + timedelta(hours=hour)
        await watchdog.run_once(now)
        await watchdog_blocked.dispatch_blocked(now)
        await pm_supervision.reconcile_office(now)


@pytest.mark.parametrize("text", [LOGIN, CHECK])
async def test_an_answer_about_the_method_neither_asks_again_nor_calls_a_developer(sqlite_db, engine, text):
    await _released()
    await _finish(await _run(await _event(engine), _reply("question", text="Кто подтверждает вход?")))
    first, = await _questions()
    await questions.answer(room="main", task_id="t", qid=first.qid, text=METHOD, by="dot")
    row = await _row()
    assert (row.status, row.lease_holder) == ("blocked", None)
    assert (await _questions())[0].status == "acked"
    again = await _event(engine)
    sent = _sent(await pm_blocks.prepare(again))
    assert METHOD in sent["reason"] and METHOD in sent["answered"][0] and sent["released"]
    assert isinstance(await _run(again, _reply("question", text="Как подтвердить вход?")), roles.Again)
    await _finish(await _run(again, _reply("wait", "dot", text)))
    await _watch((1, 3, 6))
    assert await _event(engine) is again  # nothing new, so PM is not asked either
    row = await _row()
    assert row.status == "blocked" and text in row.waiting_reason and "DOT" in row.waiting_reason
    assert len(await _questions()) == 1 and await _returns() == 0


async def test_repeated_useless_replies_become_a_wait_and_not_the_same_question(sqlite_db, engine):
    await _released()
    await _finish(await _run(await _event(engine), _reply("question", text="Кто подтверждает вход?")))
    first, = await _questions()
    await questions.answer(room="main", task_id="t", qid=first.qid, text=METHOD, by="dot")
    event = await _event(engine)
    event["failures"] = pm_blocks.FAILURES
    await _finish(await pm_blocks.prepare(event))
    async with get_session() as db:
        assert await external_wait.current(db, await db.get(RoomTaskRow, ("main", "t")))
    assert len(await _questions()) == 1


async def test_an_unfinished_fact_keeps_the_same_wait_and_the_responsible_person(sqlite_db, engine):
    await _released()
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", "t"))).responsible = "Server_Dispatcher"
    await _wait(engine)
    async with get_session() as db:
        before = (await external_wait.current(db, await db.get(RoomTaskRow, ("main", "t")))).data
    await _post("Проверил, входа пока нет")
    await _wait(engine)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t"))
        after = (await external_wait.current(db, row)).data
    assert (after["since"], after["who"], after["reason"]) == (before["since"], "dot", before["reason"])
    assert after["marks"]["message"] > before["marks"]["message"]
    assert row.responsible == "Server_Dispatcher" and row.status == "blocked"
    assert len(await _to_dot()) == 1 and not await _questions() and await _returns() == 0


async def test_a_restart_and_an_expired_lease_change_nothing(sqlite_db, engine):
    await _released()
    await _wait(engine)
    await tasks.claim(room="main", task_id="t", agent="claude", title="Сборка", lease_seconds=600)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t"))
        assert row.status == "blocked"
        row.lease_until = utc_naive_now() - timedelta(minutes=1)
    taken = len(engine)
    engine.clear()  # a new process has no memory of what it has read
    await _watch((1, 25, 50, 75))
    await pm_blocks.intake()
    assert not engine and taken == 1
    assert (await _row()).status == "blocked" and not await _questions() and await _returns() == 0


async def test_an_expired_lease_with_an_answer_goes_to_pm(sqlite_db, engine):
    await _released()
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", "t"))).status = "open"
    claim = await tasks.claim(room="main", task_id="t", agent="claude", title="Сборка", lease_seconds=600)
    asked = await questions.ask(room="main", task_id="t", agent="claude", fencing_token=claim["fencing_token"],
                                question="Кто подтверждает вход?")
    await questions.answer(room="main", task_id="t", qid=asked["qid"], text=METHOD, by="dot")
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", "t"))).lease_until = utc_naive_now() - timedelta(minutes=1)
    await watchdog.run_once()
    assert (await _row()).status == "blocked" and (await _questions())[0].status == "acked"
    assert METHOD in _sent(await pm_blocks.prepare(await _event(engine)))["reason"]


async def test_a_missed_date_reminds_the_same_operator_once(sqlite_db, engine, monkeypatch):
    await _released()
    await _wait(engine)
    later = utc_naive_now() + timedelta(hours=23, minutes=30)
    monkeypatch.setattr(pm_blocks, "utc_naive_now", lambda: later)
    await pm_blocks.intake()
    await pm_blocks.intake()
    sent = await _to_dot()
    assert len(sent) == 2 and LOGIN in sent[1]
    assert (await _row()).waiting_until == later + external_wait.CHECK_EVERY


async def test_the_fact_ends_the_wait_and_only_it_closes_the_card(sqlite_db, engine):
    await _released()
    event = await _event(engine)
    await _finish(await _run(event, _reply("wait", "dot", LOGIN)))
    await _post("Вижу успех", ident="stranger", session="Acer Broker")  # an executor under the account of DOT
    untrusted = await _event(engine)
    assert untrusted is not event and _sent(await pm_blocks.prepare(untrusted))["facts"] == []
    await _finish(await _run(untrusted, _reply("wait", "dot", LOGIN)))
    await _post("Вход codex-cloud состоялся, проба прошла")
    fact = await _event(engine)
    ident, = _sent(await pm_blocks.prepare(fact))["facts"]
    assert isinstance(await _run(fact, _reply("finished", text="Codex Cloud включён.")), roles.Again)
    await _finish(await _run(fact, _reply("finished", ident, "Codex Cloud включён и проверен.")))
    row = await _row()
    assert row.status == "done" and row.waiting_reason is None
    assert await _returns() == 0 and not await _questions()


async def test_a_step_after_the_fact_goes_to_one_executor_once(sqlite_db, engine):
    await _released()
    await _wait(engine)
    await _post("Вход состоялся, осталась проба")
    await _finish(await _run(await _event(engine), _reply("resume", text="Провести одну пробу")))
    row = await _row()
    assert row.status == "open" and "Провести одну пробу" in row.next_action and await _returns() == 1
    claim = await tasks.claim(room="main", task_id="t", agent="claude", title="Сборка", lease_seconds=600)
    await tasks.release(room="main", task_id="t", agent="claude", fencing_token=claim["fencing_token"],
                        status="blocked", note="изменений в репозитории нет")
    again = await _event(engine)
    assert isinstance(await _run(again, _reply("resume", text="Провести одну пробу")), roles.Again)
    await _watch((1, 3))
    assert await _returns() == 1


async def test_a_new_question_is_not_lost(sqlite_db, engine):
    await _released()
    await _finish(await _run(await _event(engine), _reply("question", text="Кто подтверждает вход?")))
    first, = await _questions()
    await questions.answer(room="main", task_id="t", qid=first.qid, text="Вход отклонён, нужен другой аккаунт", by="dot")
    await _finish(await _run(await _event(engine), _reply("question", "new", "Какой аккаунт использовать?")))
    _, second = await _questions()
    assert second.status == "open" and (await _row()).waiting_reason is None
    await questions.answer(room="main", task_id="t", qid=second.qid, text="Рабочий")  # the owner himself
    assert "Рабочий" in _sent(await pm_blocks.prepare(await _event(engine)))["reason"]


async def test_a_withdrawn_question_of_a_released_card_goes_back_to_pm(sqlite_db, engine):
    await _released()
    await _finish(await _run(await _event(engine), _reply("question", text="Кто подтверждает вход?")))
    first, = await _questions()
    await _post("Принял, сообщу о входе", by="claude-duet", session=None)
    async with get_session() as db:
        source = await db.scalar(select(RoomMessageRow.id).where(RoomMessageRow.message_id == "fact"))
        token = (await db.get(RoomTaskRow, ("main", "t"))).fencing_token
    await pm_withdraw._take_back(first.qid, "ответ есть", source, expected_fencing_token=token)
    assert (await _questions())[0].status == "withdrawn" and (await _row()).status == "blocked"
    assert "Принял, сообщу" in _sent(await pm_blocks.prepare(await _event(engine)))["reason"]


async def test_a_card_without_a_release_keeps_the_old_way(sqlite_db, engine):
    await _block()
    event = await _event(engine)
    assert "released" not in _sent(await pm_blocks.prepare(event))
    assert isinstance(await _run(event, _reply("wait", "dot", LOGIN)), roles.Again)
