"""No private source transcripts or automatic decisions in nightly feedback."""
import json
from datetime import UTC, datetime, timedelta

import pytest
from console_kit import client, console_app
from dashboard.console import prompt_feedback as feedback
from dashboard.console import prompt_feedback_collect as collector
from dashboard.console import prompt_feedback_effect as measure
from dashboard.console import prompt_feedback_rows as record
from dashboard.console.inbox import rules_editor
from dashboard.console.studio_team import state
from test_console_project_filters import _task
from test_inbox_dispatch import add, event
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.db.models_inbox import InboxItemRow, OwnerActionRow
from vera_shared.db.models_room import RoomTaskAnswerRow as Answer
from vera_shared.db.models_room import RoomTaskEventRow as Change
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.llm import agent_registry
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.room import questions
from vera_shared.room.owner_actions import OWNER_DEFAULT_REASON
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
START = datetime(2026, 1, 1)
END = START + timedelta(days=1)


def _clarification(n, **flags):
    body = {"room": "main", "event_id": n, "status": "answered", "answered_at": START.isoformat(),
            "question": "Реквизиты третьего лица и оплата?", "answer": "Не дублировать", "project": "vera"}
    return Doc(kind="inbox_clarification", id=str(n), body={**body, **flags})


async def test_inbox_scope_privacy_and_boundaries(sqlite_db):
    await add(sqlite_db, event(2, project="sim"), event(3, status="hidden", project="vera"),
              *(event(n, project="vera") for n in (1, 4, 5, 6, 7, 8, 9)),
              _clarification(1, answer="Не дублировать! user@example.invalid 9999999 https://private.invalid\n> Цитата"),
              _clarification(2), _clarification(3), _clarification(4, room="another"),
              _clarification(5, via_mcp=True), _clarification(6, status="open"),
              _clarification(7, answered_at=END.isoformat()), _clarification(8, project="veranda"),
              _clarification(9), Doc(kind="finance_event_result", id="9", body={"decision": "clarify"}))
    seen = await collector.collect_feedback(START, END)
    assert [r["id"] for r in seen] == ["inbox-1", "inbox-9"]
    assert seen == await collector.collect_feedback(START.replace(tzinfo=UTC), END.replace(tzinfo=UTC))
    assert seen[0]["evidence"] == "#event:1" and "dispatcher" in seen[0]["agents"]
    assert seen[1]["agents"] == ["finance"]
    assert "Не дублировать" in seen[0]["feedback"]
    for marker in ("private", "example.invalid", "9999999", "Цитата", "третьего лица"):
        assert marker not in json.dumps(seen, ensure_ascii=False)


async def test_card_answers_and_human_decisions_only(sqlite_db):
    tid = "office-item-20261221"

    def change(kind, source="human", **kwargs):
        return Change(room="main", task_id=tid, agent="owner", at=START, text="Продолжить",
                      kind=kind, source_kind=source, data=kwargs)

    await add(sqlite_db, _task(tid, "Vera", "open"),
              Question(qid=1, room="main", task_id=tid, asked_by="pm", question="private Тест?", status="open"),
              change("resumed"), change("unblocked"), change("question_closed", "service"),
              change("paused", via_mcp=True), change("answered"))
    await add(sqlite_db, Answer(qid=1, id=1, answered_by="owner", text="Сначала проверить", answered_at=START),
              Answer(qid=1, id=2, answered_by="bot", text="private", answered_at=START),
              Answer(qid=1, id=3, answered_by="owner", text="позже", answered_at=END))
    rows = await collector.collect_feedback(START, END)
    assert len(rows) == 2 and {item["kind"] for item in rows} == {"answer", "resumed"}
    assert all(r["evidence"] == "#task:main:" + tid and r["agents"] == ["pm"] for r in rows)
    assert "private" not in json.dumps(rows)
    marker = VIA_MCP.set(True)
    try:
        await questions.answer(room="main", task_id=tid, qid=1, text="automatic")
    finally:
        VIA_MCP.reset(marker)
    now = utc_naive_now()
    recent = await collector.collect_feedback(now - timedelta(minutes=2), now + timedelta(minutes=2))
    async with sqlite_db() as db:  # the answers of a work card are not given to the analyst
        (await db.get(RoomTaskRow, ("main", tid))).refs = [{"kind": "jira", "ref": "X-1"}]
        await db.commit()
    assert "answer" not in {item["kind"] for item in await collector.collect_feedback(START, END)}
    assert "automatic" not in json.dumps(recent)


async def test_editor_only_saves_topics_and_ignores_runtime_and_mcp(sqlite_db):
    start = utc_naive_now() - timedelta(seconds=2)
    project = rules_editor.rules_document("office")
    text = "Проверять сроки для sample@example.invalid"
    await rules_editor.save_rules(project, text)
    await rules_editor.save_rules(project, text)
    await rules_editor.revert_rules_document(project)
    await agent_registry.save_prompt("pm", "Автоматический промпт", 0)
    marker = VIA_MCP.set(True)
    try:
        await rules_editor.save_rules(project, "Автоматическая замена")
    finally:
        VIA_MCP.reset(marker)
    automatic = feedback.AUTOMATIC.set(True)
    try:
        await rules_editor.save_rules(project, "Подтверждение обзора")
    finally:
        feedback.AUTOMATIC.reset(automatic)
    async with client(console_app()) as owner:
        update = {"project": "vera", "id": "pm", "prompt": text, "expected_version": 1}
        assert (await owner.post("/console/api/agents/prompts", json=update)).status_code == 200
        assert (await owner.post("/console/api/agents/prompts", json=update)).status_code == 409
        assert (await owner.put("/console/api/inbox/rules", json={"text": text})).status_code == 200
    rows = await collector.collect_feedback(start, utc_naive_now() + timedelta(seconds=1))
    assert sorted(item["kind"] for item in rows) == ["common_rule", "project_rule", "project_rule", "prompt"]
    journal = json.dumps(await state.rows(feedback.JOURNAL), ensure_ascii=False)
    assert "example.invalid" not in journal and "Проверять" not in journal and "сроки" in journal
    assert "Автоматическ" not in journal and len({r["id"] for r in rows}) == 4


async def test_security_reaction_uses_decision_time_without_parameters(sqlite_db):
    await add(sqlite_db, event(41, project="vera"),
              OwnerActionRow(id=1, at=START - timedelta(days=1), source="owner_retro", recorded_by="owner",
                             used_event_id=41, system="sample", account="sample@example.invalid",
                             action="private-action", params={"extra": "private-parameter"}),
              InboxItemRow(source_kind="event", source_ref="41", personal=False, owner_action_id=1, decided_at=START))
    rows = await collector.collect_feedback(START, END)
    assert [item["kind"] for item in rows] == ["expected"]
    assert "private" not in json.dumps(rows)


async def test_personal_inbox_gives_neither_answers_nor_actions(sqlite_db):
    def item(n, personal, **kw):
        return InboxItemRow(source_kind="event", source_ref=str(n), personal=personal, **kw)

    def card(key, **kw):
        row = _task(key, "Vera", "open")
        row.personal = True
        for name, value in kw.items():
            setattr(row, name, value)
        return row

    # 1 and 2 are work; 3 marked, 4 undecided, 5 private project, 6-8 a personal card, 9 personal by its answer.
    await add(sqlite_db, *(event(n, project="personal" if n == 5 else "vera") for n in range(1, 10)),
              item(1, False), item(3, True), item(4, None), item(5, False), item(6, False),
              item(8, False, task_id="named"),
              card("vera-inbox-6"), card("by-ref", refs=[{"kind": "event", "ref": "7"}]), card("named"),
              *(_clarification(n) for n in range(1, 9)), _clarification(9, project="personal"),
              *(Doc(kind=feedback.JOURNAL, id=f"r{n}", body={
                  "id": f"r{n}", "at": START.isoformat(), "room": "main", "kind": "retry", "project": None,
                  "agent": "dispatcher", "event_id": n, "topics": "", "revert": False}) for n in range(1, 9)))
    rows = await collector.collect_feedback(START, END)
    assert sorted((r["kind"], r["evidence"]) for r in rows) == [
        ("clarification", "#event:1"), ("clarification", "#event:2"), ("retry", "#event:1"), ("retry", "#event:2")]


async def test_card_with_hidden_event_and_owner_text_is_excluded(sqlite_db):
    task = _task("linked", "office", "open")
    task.refs = [{"kind": "event", "ref": "19"}]
    await add(sqlite_db, task, event(19, status="hidden"),
              Change(room="main", task_id="linked", agent="owner", at=START, text="private",
                     kind="paused", source_kind="human"))
    assert not await collector.collect_feedback(START, END)


async def test_answers_of_pm_and_agents_are_not_feedback_of_the_owner(sqlite_db):
    await add(sqlite_db, _task("t", "Vera", "open"),
              *[Question(qid=n, room="main", task_id="t", asked_by="codex", question="Какой формат?", status="open")
                for n in (1, 2, 3)])
    for qid, by in enumerate(("pm", "claude-duet", "owner"), 1):
        await questions.answer(room="main", task_id="t", qid=qid, text=f"Ответ {by}", by=by)
    now = utc_naive_now()
    found = json.dumps(await collector.collect_feedback(now - timedelta(minutes=2), now + timedelta(minutes=2)),
                       ensure_ascii=False)
    assert "Ответ owner" in found and "Ответ pm" not in found and "claude-duet" not in found


async def test_default_console_reason_is_not_quoted_as_the_owner(sqlite_db):
    tid = "office-item-20261225"
    await add(sqlite_db, _task(tid, "Vera", "open"),
              *(Change(room="main", task_id=tid, agent="owner", at=START, kind=kind, source_kind="human",
                       text=text, data={})
                for kind, text in (("paused", OWNER_DEFAULT_REASON), ("cancelled", "Это дубль"))))
    rows = {r["kind"]: r["feedback"] for r in await collector.collect_feedback(START, END)}
    assert rows == {"paused": "Пауза", "cancelled": "Это дубль"}


PRIVATE = "user@example.invalid /home/dima/notes.txt password: dummy12345 Иван Петров"


def _verdict(task, kind, at=START, **data):
    return Change(room="main", task_id=task, agent="office-qa", at=at, kind=kind, source_kind="service",
                  text=f"ОТК {PRIVATE}", data=data)


async def test_qa_refusals_and_dispatcher_overrides_carry_only_kind_and_topics(sqlite_db):
    inbox, own, home = _task("vera-inbox-77", "Vera", "open"), _task("dev", "Vera", "open"), _task("p", "Vera")
    inbox.created_by = "office_dashboard"
    home.personal = True
    await add(sqlite_db, inbox, own, home, event(77),
              Change(room="main", task_id="vera-inbox-77", agent="owner", at=START, kind="cancelled",
                     source_kind="human", text=f"Это дубль {PRIVATE}", data={}),
              Change(room="main", task_id="dev", agent="owner", at=START, kind="cancelled",
                     source_kind="human", text="Не нужно", data={}),
              _verdict("dev", "qa_rejected", review=f"Нет теста. {PRIVATE}", developer="someone"),
              _verdict("dev", "qa_rejected"),  # technical: nobody judged the code
              _verdict("p", "qa_rejected", review="Нет теста"),
              _verdict("dev", "qa_passed", review="Принято"))
    rows = await collector.collect_feedback(START, END)
    kinds = {row["kind"]: row for row in rows}
    assert sorted(kinds) == ["cancelled", "dispatcher_override", "qa_rejected"] and len(rows) == 3
    override, refusal = kinds["dispatcher_override"], kinds["qa_rejected"]
    assert override["feedback"] == "Владелец изменил решение диспетчера · Отмена · дубликаты"
    assert override["agents"] == record._agents("dispatcher")
    assert refusal["feedback"] == "ОТК отклонил работу · проверка"
    assert refusal["agents"] == record._agents("pm") and refusal["evidence"] == "#task:main:dev"
    assert kinds["cancelled"]["feedback"] == "Не нужно"
    text = json.dumps(rows, ensure_ascii=False)
    for marker in ("example.invalid", "/home", "dummy12345", "Иван", "Петров"):
        assert marker not in text


async def test_personal_card_gives_nothing_and_ordinary_card_does(sqlite_db):
    home, plain, sent = _task("home", "Vera", "open"), _task("plain", "Vera", "open"), _task("vera-inbox-78", "Vera")
    home.personal = sent.personal = True
    sent.created_by = "office_dashboard"
    cards = (home, plain)
    await add(sqlite_db, *cards, sent, event(78),
              *(Question(qid=n, room="main", task_id=t.task_id, asked_by="pm", question="Срок?", status="open")
                for n, t in enumerate(cards, 1)),
              *(Change(room="main", task_id=t.task_id, agent="owner", at=START, kind=kind, source_kind="human",
                       text=f"Не сейчас {t.task_id}", data={})
                for t in (*cards, sent) for kind in ("paused", "cancelled")))
    await add(sqlite_db, *(Answer(qid=n, id=n, answered_by="owner", text=f"Ответ {n}", answered_at=START)
                           for n in (1, 2)))
    rows = await collector.collect_feedback(START, END)
    assert sorted(r["kind"] for r in rows) == ["answer", "cancelled", "paused"]
    assert {r["evidence"] for r in rows} == {"#task:main:plain"}
    assert "home" not in json.dumps(rows) and "Ответ 1" not in json.dumps(rows, ensure_ascii=False)
    now = utc_naive_now()
    await feedback.note_edit("project_rule", project="personal", text="сроки")
    await feedback.note_edit("project_rule", project="office", text="сроки")
    recent = await collector.collect_feedback(now - timedelta(minutes=1), now + timedelta(minutes=1))
    assert [r["project"] for r in recent] == ["office"]


async def test_override_of_a_card_with_hidden_source_is_excluded(sqlite_db):
    task = _task("vera-inbox-19", "office", "open")
    task.created_by = "office_dashboard"
    await add(sqlite_db, task, event(19, status="hidden"),
              Change(room="main", task_id="vera-inbox-19", agent="owner", at=START, kind="cancelled",
                     source_kind="human", text="Отмена"),
              _verdict("vera-inbox-19", "qa_rejected", review="Нет теста"))
    assert not await collector.collect_feedback(START, END)


async def test_effect_compares_equal_windows_and_admits_little_data(sqlite_db):
    at = START + timedelta(days=7)
    rows = []
    for side, moment in (("b", START + timedelta(hours=1)), ("a", at + timedelta(hours=1))):
        for n in range(5):
            key = f"{side}{n}"
            rows += [_task(key, "Vera", "open"),
                     Change(room="main", task_id=key, agent="pm", at=moment, kind="progress", data={})]
            judged = "qa_rejected" if side == "b" and n < 3 else "qa_passed"
            rows.append(_verdict(key, judged, moment, review="Проверено"))
        rows.append(_verdict(f"{side}0", "qa_rejected", moment))  # technical, not counted
    rows += [Question(qid=n, room="main", task_id=f"b{n}", asked_by="pm", question="?", status="answered",
                      asked_at=START + timedelta(hours=1)) for n in (1, 2, 3)]
    await add(sqlite_db, *rows)
    await add(sqlite_db, Answer(qid=1, id=1, answered_by="owner", text="да", answered_at=at),
              Answer(qid=2, id=2, answered_by="owner", text="да", answered_at=at),
              Answer(qid=3, id=3, answered_by="pm", text="да", answered_at=at))
    result = await measure.effect(at, now=at + timedelta(days=30))
    assert result["days"] == 7
    assert result["before"] == {"cards": 5, "asked": 2, "reviews": 5, "rejected": 3}
    assert result["after"] == {"cards": 5, "asked": 0, "reviews": 5, "rejected": 0}
    assert (result["questions"]["before"], result["questions"]["after"]) == (0.4, 0.0)
    assert (result["rejections"]["before"], result["rejections"]["after"]) == (0.6, 0.0)
    assert result["rejections"]["text"] == "До 60% из 5, после 0% из 5"
    assert (await measure.effect(at, project="itstep", now=at + timedelta(days=30)))["questions"] == {
        "before": None, "after": None, "text": measure.LITTLE}
    short = await measure.effect(at, now=at + timedelta(days=1))
    assert short["days"] == 1 and short["rejections"]["text"] == measure.LITTLE
    assert (await measure.effect(at, now=at))["questions"]["text"] == measure.LITTLE
