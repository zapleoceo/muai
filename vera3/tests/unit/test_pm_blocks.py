"""PM lifts a known block by a rule and asks one question about a new one. The answer becomes a rule."""
import json
from datetime import timedelta

import pytest
from dashboard import pm_supervision, watchdog_blocked
from dashboard.console import pm_blocks, pm_server_role
from dashboard.console.department import roles
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from test_pm_server_role import _finish, _run
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_department import DepartmentRunRow
from vera_shared.db.models_room import (
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.inbox.project_rules import PROJECT_RULES_KIND
from vera_shared.office import block_rules, delivered
from vera_shared.office.auto_release import cards
from vera_shared.room import questions, task_progress, tasks
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
REASON = "сборка падает: нет свободного места на диске"
LINE = "нет места на диске → очистить кэш сборки и повторить"


async def _qa(db, row, kind, data, text):
    """A record of the removed code review, as its service wrote them."""
    row.updated_at = utc_naive_now()
    await record_event(db, room=row.room, task_id=row.task_id, kind=kind, agent="office-qa",
                       fencing_token=row.fencing_token, data=data, text=text, source_kind=SERVICE)


@pytest.fixture
def engine(monkeypatch):
    events = {}

    async def enqueue(role, source, kind, external_id, payload, *, priority="batch", rank=2):
        return events.setdefault((kind, external_id), {"id": external_id, "kind": kind, "data": {"payload": payload}})

    monkeypatch.setattr(roles, "enqueue", enqueue)
    monkeypatch.setenv("PM_ENGINE", "on")
    return events


async def _block(key="t", reason=REASON, *, project="muai", **fields):
    claim = await tasks.claim(room="main", task_id=key, agent="claude", title="Сборка", lease_seconds=600)
    await task_progress.set_state(room="main", task_id=key, agent="claude", fencing_token=claim["fencing_token"],
                                  state="blocked", reason=reason)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        for name, value in ({"project": project, "auto_pickup": True, "priority": 2,
                             "lease_until": utc_naive_now() - timedelta(minutes=1)} | fields).items():
            setattr(row, name, value)


async def _rules(text):
    async with get_session() as db:
        await db.merge(Item(kind=PROJECT_RULES_KIND, id="vera", body={"text": text}))


async def _event(engine, key="t"):
    await pm_blocks.intake()
    return next((e for (kind, ident), e in reversed(engine.items()) if ident.startswith(f"{key}:")), None)


def _sent(request):
    return json.loads(request.messages[1]["content"])


def _reply(kind, ref="", text=""):
    return json.dumps({"kind": kind, "ref": ref, "text": text})


async def _row(key="t"):
    async with get_session() as db:
        return await db.get(RoomTaskRow, ("main", key))


async def test_pm_finished_keeps_the_current_release_remainder(sqlite_db, engine):
    async with get_session() as db:
        task = RoomTaskRow(room="main", task_id="t", title="Визуальная сверка", project="muai",
                           status="open", auto_pickup=True, created_by="claude")
        db.add(task)
        await db.flush()
        await cards.lease(db, task, ("muai", 1597), "Автовыпуск")
        release = cards.Card("t", task.fencing_token, 2, True, "muai", 1597)

    assert await cards.finish(release, merge="a" * 40, said="выкладка подтверждена", deploy=123,
                              pull_body="- Не закрывать: требуется полная визуальная сверка.")
    stopped = await _row()
    assert stopped.status == "blocked"
    event = await _event(engine)
    result = "Изменения выпущены. Полная визуальная сверка остаётся отдельной работой."
    assert isinstance(await _run(event, _reply("finished", text=result)), roles.Again)  # it must name the next step

    task = await _row()
    assert task.status == "blocked" and task.note == stopped.note
    async with get_session() as db:
        assert not await db.scalar(select(RoomTaskEventRow.id).where(RoomTaskEventRow.kind == "done"))


async def _questions():
    async with get_session() as db:
        return list(await db.scalars(select(RoomTaskQuestionRow).order_by(RoomTaskQuestionRow.qid)))


async def test_a_line_of_the_rules_lifts_the_block_and_is_named_on_the_card(sqlite_db, engine):
    await _rules(f"Проверять сборку.\n- Блокировка PM: {LINE}\nБлокировка PM: нет места → удалить старую базу")
    await _block()
    event = await _event(engine)
    rule, = _sent(await pm_blocks.prepare(event))["rules"]  # the line about a deletion is never offered
    assert rule["text"] == LINE
    await _finish(await _run(event, _reply("rule", rule["id"])))
    row = await _row()
    assert (row.status, row.lease_holder) == ("open", None)
    async with get_session() as db:
        note = await db.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "watchdog_action"))
    assert LINE in note.text and "правила проекта" in note.text and note.data["rule"] == rule["id"]
    assert not await _questions()
    # The rule did not help: the next block of the same card is a new case.
    await _block()
    again = await _event(engine)
    assert again is not event and _sent(await pm_blocks.prepare(again))["rules"] == []


async def _finish_blocked(key, note, **fields):
    claim = await tasks.claim(room="main", task_id=key, agent="claude", title="Сборка", lease_seconds=600)
    await tasks.release(room="main", task_id=key, agent="claude", fencing_token=claim["fencing_token"],
                        status="blocked", note=note)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        for name, value in ({"project": "muai", "auto_pickup": True, "priority": 2} | fields).items():
            setattr(row, name, value)


async def test_a_card_finished_as_blocked_is_read_before_its_next_check(sqlite_db, engine):
    await _rules(f"Блокировка PM: {LINE}")
    await _finish_blocked("t", REASON, next_checkpoint_at=utc_naive_now() + timedelta(minutes=15))
    event = await _event(engine)
    sent = _sent(await pm_blocks.prepare(event))
    assert REASON in json.dumps(sent, ensure_ascii=False)
    await _finish(await _run(event, _reply("rule", sent["rules"][0]["id"])))
    assert (await _row()).status == "open"


async def test_a_later_claim_does_not_hide_the_block(sqlite_db, engine):
    await _finish_blocked("t", REASON)
    claim = await tasks.claim(room="main", task_id="t", agent="dot", title="Сборка", lease_seconds=600)
    await task_progress.progress(room="main", task_id="t", agent="dot", fencing_token=claim["fencing_token"],
                                 result="место очищено, осталось повторить сборку")
    assert await _event(engine) is None  # a live lease: the holder decides
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t"))
        assert row.status == "blocked"
        row.lease_until = utc_naive_now() - timedelta(minutes=1)
    sent = json.dumps(_sent(await pm_blocks.prepare(await _event(engine))), ensure_ascii=False)
    assert REASON in sent and "осталось повторить сборку" in sent


async def _released(key="t", receipt="qa"):
    """The state that `auto_release.finish` leaves: a confirmed release, a remainder and the next check ahead."""
    await _finish_blocked(key, REASON, next_checkpoint_at=utc_naive_now() + timedelta(minutes=15),
                          refs=[{"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/11"}],
                          next_action="Сделать экран. Критерий: экран открыт.")
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        if receipt == "qa":
            await _qa(db, row, "qa_deployed", {"repo": "muai", "pr": 11, "project": "muai", "sha": "a" * 40,
                                               "merge": "c" * 40}, "выкладка подтверждена")
        else:
            await _read(db, row, receipt)


async def _read(db, row, stage):
    await record_event(db, room=row.room, task_id=row.task_id, kind="watchdog_action", agent="watchdog",
                       source_kind=SERVICE, fencing_token=row.fencing_token, text=stage,
                       data={"action": "pr_release_wait", "pr": "https://github.com/zapleoceo/muai/pull/11", "stage": stage,
                             "merge_sha": "c" * 40, "deploy_run": "https://github.com/zapleoceo/muai/actions/runs/22"})


async def _still_released(key="t"):
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        assert await delivered.delivery(db, row)
        assert row.next_action.startswith(delivered.MARK) and row.next_action.count(delivered.MARK) == 1
        assert "pull/11" in row.next_action and "c" * 40 in row.next_action and REASON in row.next_action
        assert "Критерий: экран открыт" in row.next_action
        return row


@pytest.mark.parametrize("receipt", ["qa", delivered.DEPLOYED])
async def test_a_released_card_returns_only_for_its_remainder(sqlite_db, engine, receipt):
    await _rules(f"Блокировка PM: {LINE}")
    await _released(receipt=receipt)
    event = await _event(engine)
    ident = _sent(await pm_blocks.prepare(event))["rules"][0]["id"]
    await _finish(await _run(event, _reply("rule", ident)))
    assert (await _still_released()).status == "open"


async def test_a_merge_without_a_deployment_is_not_a_release(sqlite_db):
    await _released(receipt="влит, ждёт подтверждённой выкладки")
    async with get_session() as db:
        assert not await delivered.delivery(db, await db.get(RoomTaskRow, ("main", "t")))


async def test_a_new_hand_in_outdates_the_release(sqlite_db):
    await _released(receipt=delivered.DEPLOYED)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t"))
        assert await delivered.delivery(db, row)
        await _qa(db, row, "qa_submitted", {"repo": "muai", "pr": 12, "project": "muai", "sha": "d" * 40}, "сдано")
        assert not await delivered.delivery(db, row)


async def _auto(db, row, deploy, step="deployed", pr=11):
    await record_event(db, room=row.room, task_id=row.task_id, kind="metadata_updated", agent=delivered.auto_release.NAME,
                       source_kind=SERVICE, fencing_token=row.fencing_token, text=step,
                       data={"action": "auto_release", "step": step, "repo": "muai", "pr": pr, "merge": "c" * 40, "deploy": deploy})


@pytest.mark.parametrize("receipt", ["qa", delivered.DEPLOYED])
@pytest.mark.parametrize("change", ["project", "pull", "review"])
async def test_a_release_belongs_to_the_current_work_only(sqlite_db, receipt, change):
    await _released(receipt=receipt)
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t"))
        assert await delivered.delivery(db, row)
        if change == "project":
            row.project = "sim"
        elif change == "pull":
            row.refs = [*row.refs, {"kind": "pr", "ref": "https://github.com/zapleoceo/muai/pull/12"}]
        else:
            await record_event(db, room=row.room, task_id=row.task_id, kind="review", agent="dot",
                               fencing_token=row.fencing_token, text="сдано снова", source_kind="agent")
        assert not await delivered.delivery(db, row)
        assert await delivered.only_rest(db, row, REASON) == {}


@pytest.mark.parametrize("deploy", [22, None])
async def test_the_server_release_is_read_too(sqlite_db, deploy):
    await _released(receipt="влит, ждёт подтверждённой выкладки")
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t"))
        await _auto(db, row, deploy)
        assert bool(await delivered.delivery(db, row)) is (deploy is not None)
        assert await delivered.only_rest(db, row, REASON) == {"verify": True}
        assert ("выкладка не требовалась" in row.next_action) is (deploy is None)
        await _auto(db, row, None, step="ci")
        assert not await delivered.delivery(db, row)


async def test_an_answer_returns_a_released_card_only_for_its_remainder(sqlite_db, engine):
    await _released()
    await _finish(await _run(await _event(engine), _reply("question", text="Что удалить?")))
    question, = await _questions()
    await questions.answer(room="main", task_id="t", qid=question.qid, text="Очистить кэш", by="dot")
    assert (await _row()).status == "blocked"  # the code is out, so PM reads the answer before anybody works
    again = await _event(engine)
    assert "Очистить кэш" in _sent(await pm_blocks.prepare(again))["reason"]
    await _finish(await _run(again, _reply("resume", text="Очистить кэш сборки")))
    assert (await _still_released()).status == "open"


async def test_a_card_finished_as_blocked_on_a_dependency_waits_for_it(sqlite_db, engine):
    await _finish_blocked("t", "depends_on=other", depends_on=["other"])
    assert await _event(engine) is None


@pytest.mark.parametrize("by", ["owner", "claude-duet", "dot"])
async def test_a_new_case_is_one_question_and_the_answer_becomes_a_rule(sqlite_db, engine, by):
    await _block()
    await _block("same")
    first, second = await _event(engine), await _event(engine, "same")
    await _finish(await _run(first, _reply("question", text="На диске нет места. Что можно удалить?")))
    question, = await _questions()
    assert question.asked_by == "pm" and (await _row()).status == "blocked"
    assert await _event(engine) is first  # an open question starts nothing new
    waiting = await _run(second, _reply("same", str(question.qid)))
    assert isinstance(waiting, roles.Wait) and len(await _questions()) == 1
    await questions.answer(room="main", task_id="t", qid=question.qid, text="Очистить кэш сборки", by=by)
    assert (await _row()).status == "open"
    asked = await _run(second, _reply("same", str(question.qid)))
    assert isinstance(asked, roles.Again) and asked.memo is not None  # not a failure
    rule, = _sent(await pm_blocks.prepare(second))["rules"]
    assert REASON in rule["text"] and "Очистить кэш сборки" in rule["text"]
    await _finish(await _run(second, _reply("rule", rule["id"])))
    assert (await _row("same")).status == "open" and len(await _questions()) == 1


async def test_an_answer_about_a_payment_becomes_a_rule(sqlite_db, engine):
    await _block()
    await _block("same")
    await _finish(await _run(await _event(engine), _reply("question", text="Оплатить хостинг?")))
    question, = await _questions()
    await questions.answer(room="main", task_id="t", qid=question.qid, text="Да")
    rule, = _sent(await pm_blocks.prepare(await _event(engine, "same")))["rules"]
    assert "Оплатить хостинг? Ответ: Да" in rule["text"]


async def test_a_short_answer_becomes_a_rule_together_with_its_question(sqlite_db, engine):
    await _block()
    await _block("same")
    await _finish(await _run(await _event(engine), _reply("question", text="Очистить кэш сборки?")))
    question, = await _questions()
    await questions.answer(room="main", task_id="t", qid=question.qid, text="Да")
    rule, = _sent(await pm_blocks.prepare(await _event(engine, "same")))["rules"]
    assert "Очистить кэш сборки? Ответ: Да" in rule["text"]


@pytest.mark.parametrize("change", [{"personal": True}, {"refs": [{"kind": "jira", "ref": "ORCH-1"}]}])
async def test_an_answer_leaves_the_rules_when_its_card_becomes_closed(sqlite_db, engine, change):
    await _block()
    await _block("same")
    await _finish(await _run(await _event(engine), _reply("question", text="Что удалить?")))
    question, = await _questions()
    await questions.answer(room="main", task_id="t", qid=question.qid, text="Очистить кэш")
    second = await _event(engine, "same")
    assert len(_sent(await pm_blocks.prepare(second))["rules"]) == 1
    async with get_session() as db:
        for name, value in change.items():
            setattr(await db.get(RoomTaskRow, ("main", "t")), name, value)
    assert _sent(await pm_blocks.prepare(second))["rules"] == []


async def test_a_question_on_a_personal_card_stays_there(sqlite_db, engine):
    await _block()
    await _block("secret")
    await _finish(await _run(await _event(engine, "secret"), _reply("question", text="Личный вопрос?")))
    question, = await _questions()
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", "secret"))).personal = True
    request = await pm_blocks.prepare(await _event(engine))
    assert "Личный вопрос?" not in request.messages[1]["content"]
    assert isinstance(await _run(await _event(engine), _reply("same", str(question.qid))), roles.Again)


@pytest.mark.parametrize("reason,text", [
    (REASON, "Удалить старую базу"), ("нужно удалить старую базу", "Да")])
async def test_consent_to_a_deletion_is_not_repeated(sqlite_db, engine, reason, text):
    await _block(reason=reason)
    await _finish(await _run(await _event(engine), _reply("question", text="Как продолжить?")))
    question, = await _questions()
    await questions.answer(room="main", task_id="t", qid=question.qid, text=text)
    async with get_session() as db:
        assert (await db.get(Item, (block_rules.CASE, str(question.qid)))).body["state"] == block_rules.ASKED


@pytest.mark.parametrize("fields", [
    {"project": "itstep"}, {"auto_pickup": False}, {"priority": 3},
    {"waiting_decision_owner": "owner"}, {"depends_on": ["absent"]}, {"pending_handoff_to": "dot"},
    {"lease_until": utc_naive_now() + timedelta(hours=2)}])
async def test_a_protected_or_held_card_is_not_read(sqlite_db, engine, fields):
    await _block(**fields)
    assert await _event(engine) is None




async def test_a_bad_reply_is_repeated_and_then_becomes_a_question(sqlite_db, engine):
    await _block()
    event = await _event(engine)
    for reply in ("нет", _reply("rule", "rule-unknown"), _reply("question")):
        assert isinstance(await _run(event, reply), roles.Again)
    event["failures"] = pm_blocks.FAILURES
    await _finish(await pm_blocks.prepare(event))
    question, = await _questions()
    assert REASON in question.question
    assert await st.find(block_rules.CASE, str(question.qid))


async def test_a_block_is_taken_once(sqlite_db, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    monkeypatch.setitem(roles.ROLES, "pm", pm_server_role.ROLE)
    await _block()
    seen, find = [], pm_blocks._find

    async def spy(db, key, block, **kwargs):
        seen.append(key)
        return await find(db, key, block, **kwargs)

    monkeypatch.setattr(pm_blocks, "_find", spy)
    await pm_blocks.intake()
    await pm_blocks.intake()
    async with get_session() as db:
        run, = await db.scalars(select(DepartmentRunRow))
    assert seen == ["t"] and run.agent == "pm" and run.external_id.startswith("t:")


async def test_a_released_card_returns_for_its_remainder_after_the_improvement(sqlite_db, engine):
    await _released()
    await _finish(await _run(await _event(engine), _reply("lack", text="нет доступа к диску сборки")))
    lack, = (await _row()).depends_on
    late = utc_naive_now() + timedelta(minutes=20)
    await watchdog_blocked.dispatch_blocked(late)
    await pm_supervision.reconcile_office(late + timedelta(minutes=20))
    assert (await _row()).status == "blocked"
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", lack))).status = "done"
    for hours in (2, 4, 6):
        await watchdog_blocked.dispatch_blocked(late + timedelta(hours=hours))
        await pm_supervision.reconcile_office(late + timedelta(hours=hours))
    assert (await _still_released()).status == "open"


@pytest.mark.parametrize("auto", [False, True])
@pytest.mark.parametrize("accepted", [True, False])
async def test_expired_report_receipt_goes_to_pm_before_reassignment(sqlite_db, engine, auto, accepted):
    from vera_shared.db.models_room import RoomMessageRow
    from vera_shared.office.pm_recovery import recover
    from vera_shared.room.task_attention import attention_map

    await tasks.claim(room="main", task_id="t", agent="claude", title="Подготовить отчёт", lease_seconds=600)
    now = utc_naive_now()
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t"))
        row.project, row.auto_pickup, row.priority = "zapleo", auto, 2
        row.lease_until = row.waiting_until = now - timedelta(seconds=1)
        row.waiting_reason = "Жду бюджет отдельной кампании"
        row.last_progress_text = "Передан отчёт v2"
        row.last_progress_at = now - timedelta(minutes=2)
        db.add(RoomMessageRow(room="main", task_id="t", from_agent="dot", to_agent="pm", message_id="r",
                              created_at=now, body="Отчёт принят" if accepted else "Отчёт не принят"))
        await db.flush()
        label = (await attention_map(db, [row], now))["main", "t"]
        assert await recover(db, row, label, now)
        assert row.status == ("blocked" if accepted else "open")
        assert not row.lease_holder
    event = await _event(engine)
    if not accepted:
        assert not event
        return
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "t"))
        later = now + timedelta(minutes=2)
        label = (await attention_map(db, [row], later))["main", "t"]
        assert not await recover(db, row, label, later)
    assert "Отчёт принят" in _sent(await pm_blocks.prepare(event))["reason"]
    await _finish(await _run(event, _reply("finished", text="Отчёт v2 передан и принят.")))
    assert (await _row()).status == "done"
