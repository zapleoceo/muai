"""Одна пробная карточка, три правки справки и три последовательных выпуска без сети."""
from __future__ import annotations

import json

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import open_task
from sqlalchemy import select
from test_office_broker_ci import _card, _ready, env, github, pickup  # noqa: F401
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.auto_release import cards, hand_in
from vera_shared.office.executors import broker_pr, broker_runs
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.executors.broker_updates import GREW, CardUpdates
from vera_shared.room.task_errors import StaleLease
from vera_shared.room.task_steps import steps_count

pytestmark = pytest.mark.asyncio
PLAN = ["Заголовок справки", "Текст инструкции", "Описание кнопки"]


async def _start(db):
    broker = FakeBroker()
    ex = await _ready(db, broker)
    await open_task(db, "t1")
    await ex.tick()
    assert len(broker.submitted) == 1
    return ex, broker


async def _history(db, kind):
    async with db() as s:
        return list(await s.scalars(select(Event).where(Event.task_id == "t1", Event.kind == kind)))


async def test_three_releases(sqlite_db, pickup, github, monkeypatch):  # noqa: F811
    prs = []

    async def opened(pub, *_):
        assert pub["files"] == 1
        prs.append(pub["head_sha"])
        return broker_pr.PullRequest(f"https://github.com/zapleoceo/Webworms/pull/{800 + len(prs)}")

    monkeypatch.setattr(broker_runs, "open_pull_request", opened)
    ex, broker = await _start(sqlite_db)
    broker.emit(101, "office.update", update={"steps": PLAN, "progress": "Разобрался в справке."})
    await ex.tick()
    assert steps_count((await _card(sqlite_db)).steps) == "0/3"
    for number in (1, 2, 3):
        run_id = 100 + number
        if number > 1:
            await ex.tick()
            assert len(broker.submitted) == number
            prompt = broker.submitted[-1].prompt
            assert PLAN[number - 1] in prompt
            assert broker.submitted[-1].base_branch is None
        update = {"step_done": number, "result": f"Обновлена часть справки {number}.",
                  "submit": "next" if number < 3 else "review"}
        broker.emit(run_id, "office.update", update=update)
        broker.emit(run_id, "workspace.published", project_key="office", branch=f"docs/{number}",
                    head_sha=str(number) * 40, files=1)
        broker.emit(run_id, "run.completed", final_text="OFFICE " + json.dumps(update))
        await ex.tick()
        row = await _card(sqlite_db)
        assert steps_count(row.steps) == f"{number}/3"
        assert row.note.count(update["result"]) == 1 and "OFFICE {" not in row.note
        await hand_in.sweep()
        (release,) = await cards.releases()
        assert release.pr == 800 + number
        assert await cards.finish(release.ours[0], merge=str(number) * 40, said="Проверено", pull_body="")
        row = await _card(sqlite_db)
        assert row.status == ("open" if number < 3 else "done")
        if number < 3:
            async with sqlite_db() as s:
                past = await pickup_returns(s, "main", "t1")
                assert not past.submitted and not past.rework
    assert prs == [str(i) * 40 for i in (1, 2, 3)]
    (done,) = await _history(sqlite_db, "done")
    assert done.data["owner_result"] == "Обновлена часть справки 3."
    assert sum(e.text == "Разобрался в справке." for e in await _history(sqlite_db, "progress")) == 1


async def test_answer_only_and_unfinished_plan(sqlite_db, pickup):  # noqa: F811
    ex, broker = await _start(sqlite_db)
    answer = "В справке уже есть раздел о сохранении черновика."
    broker.emit(101, "office.update", update={"steps": PLAN, "result": answer, "submit": "done"})
    broker.emit(101, "workspace.published", project_key="office", branch=None, files=0)
    broker.emit(101, "run.completed", final_text=answer)
    await ex.tick()
    assert (await _card(sqlite_db)).status == "done"
    (done,) = await _history(sqlite_db, "done")
    assert done.data["owner_result"] == answer


async def test_only_own_card_and_valid_steps(sqlite_db, pickup):  # noqa: F811
    ex, broker = await _start(sqlite_db)
    broker.emit(101, "office.update", update={"steps": PLAN, "task_id": "elsewhere"})
    broker.emit(101, "office.update", update={"step_done": 4, "steps": PLAN})
    broker.emit(101, "office.update", update={"progress": "Проверяю пример."})
    await ex.tick()
    row = await _card(sqlite_db)
    assert not row.steps and row.last_progress_text == "Проверяю пример."
    updates = CardUpdates()
    for seq, fields in enumerate(({"send": "xx"}, {"event_get": 3}, {"step_done": True},
                                  {"steps": [{"text": "fake", "ref": "fake"}]}, {"submit": "open"})):
        updates.receive(seq, {"update": fields})
    assert not updates.pending


async def _estimates(db):
    async with db() as s:
        rows = await s.scalars(select(Event).where(Event.task_id == "t1").order_by(Event.id))
        return [(e.data.get("previous_estimate_hours"), e.data["estimate_hours"], e.data.get("estimate_reason"))
                for e in rows if "estimate_hours" in (e.data or {})]


async def test_estimate_and_what_is_left_reach_the_card(sqlite_db, pickup):  # noqa: F811
    ex, broker = await _start(sqlite_db)
    # Брокер без этих полей событие не передаёт, с ними передаёт ту же строку второй раз.
    broker.emit(101, "message.delta", text='OFFICE {"remaining_hours":1.5}')
    broker.emit(101, "office.update", update={"remaining_hours": 1.5})
    await ex.pump()
    (run,) = ex.runs.values()
    assert (await _card(sqlite_db)).estimate_hours == 1.5 and not run.updates.reported
    broker.emit(101, "office.update", update={"progress": "Первый шаг готов.", "remaining_hours": 1})
    broker.emit(101, "message.delta", text='OFFICE {"remaining_hours":3}')
    await ex.pump()
    row = await _card(sqlite_db)
    assert row.estimate_hours == 3 and row.last_progress_text == "Первый шаг готов."
    assert await _estimates(sqlite_db) == [(None, 1.5, None), (1.5, 1, None), (1, 3, GREW)]


async def test_only_a_plain_estimate_is_read_from_the_text_of_the_model():
    updates = CardUpdates()
    for seq, fields in enumerate(({"remaining_hours": 0}, {"remaining_hours": True}, {"remaining_hours": "2"},
                                  {"remaining_hours": 10_001}, {"estimate_reason": "Без числа"})):
        updates.receive(seq, {"update": fields})
    for seq, text in enumerate(('OFFICE {"remaining_hours":2,"progress":"Готово"}', 'OFFICE {"steps":["План"]}',
                                "remaining_hours 2", 'OFFICE {"remaining_hours":', "OFFICE [2]", None), start=10):
        updates.said(seq, text)
    assert not updates.pending
    updates.said(20, ' OFFICE {"remaining_hours":2,"estimate_reason":"Нашёлся второй экран"} ')
    assert updates.pending[20]["remaining_hours"] == 2 and updates.pending[20]["estimate_reason"]


async def test_replay_keeps_checked_steps_and_single_report(sqlite_db, pickup):  # noqa: F811
    ex, broker = await _start(sqlite_db)
    broker.emit(101, "office.update", update={"progress": "План составлен.", "steps": PLAN})
    await ex.pump()
    (run,) = ex.runs.values()
    broker.emit(101, "office.update", update={"step_done": 1})
    await ex.pump()
    run.after_seq = 0
    run.updates = CardUpdates()
    await ex.pump()
    assert run.updates.reported
    assert steps_count((await _card(sqlite_db)).steps) == "1/3"
    assert sum(ev.text == "План составлен." for ev in await _history(sqlite_db, "progress")) == 1
    counts = [ev.data["steps"] for ev in await _history(sqlite_db, "metadata_updated")
              if (ev.data or {}).get("steps")]
    assert counts == ["0/3", "1/3"]


async def test_lease_lost_after_poll(sqlite_db, pickup):  # noqa: F811
    ex, _broker = await _start(sqlite_db)
    (run,) = ex.runs.values()
    run.updates.receive(1, {"update": {"progress": "Нельзя записать.", "steps": PLAN}})
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", "t1"))).fencing_token += 1
        await s.commit()
    with pytest.raises(StaleLease):
        await broker_runs.apply_updates(ex.holder, run)
    assert not (await _card(sqlite_db)).steps
    assert not any(ev.text == "Нельзя записать." for ev in await _history(sqlite_db, "progress"))


async def test_failed_publication_cannot_finish_as_answer(sqlite_db, pickup):  # noqa: F811
    ex, broker = await _start(sqlite_db)
    broker.emit(101, "office.update", update={"result": "Изменили текст справки.", "submit": "done"})
    broker.emit(101, "workspace.published", project_key="office", files=0, error_class="workspace_path_refused")
    broker.emit(101, "run.completed", final_text="Изменили текст справки.")
    await ex.pump()
    assert (await _card(sqlite_db)).status != "done"
