"""Who asks names the kind of the decision: Office cards, inbox questions and the dispatcher (`decision_kind`)."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from typing import get_args

import pytest
from golden_inbox_cases import load_cases
from golden_inbox_kit import prepare_inbox, run_case, scripted_ports
from sqlalchemy import select
from vera_mcp.room_common import Matter
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskQuestionRow, RoomTaskRow
from vera_shared.inbox.clarification import (
    KIND,
    answer_clarification,
    request_clarification,
)
from vera_shared.inbox.dispatch_core.prompt import GOOD
from vera_shared.inbox.dispatch_core.verdict import RESPONSE_FORMAT, parse_verdict
from vera_shared.office import agent_answer, answer_rule
from vera_shared.office.decision_kind import (
    GUIDE,
    KINDS,
    LABELS,
    OWNER_KINDS,
    STEPS,
    WORK,
    known,
)
from vera_shared.office.pm_consent import owner_decides, question_needs_owner
from vera_shared.office.pm_engine import WITH_PM, WITH_PRIVATE
from vera_shared.office.question_route import first_responder
from vera_shared.office.request_terms import kind_note
from vera_shared.pult_bridge import SEAT
from vera_shared.room import questions, tasks
from vera_shared.timeutil import utc_naive_now

R, T = "main", "t"
DOT_SEAT = {"session": "DOT", "instance": "i"}
AGENTS = [("claude-duet", {}), ("dot", DOT_SEAT), ("codex", {})]
#: The words say nothing special, only the one who asks knows that the owner decides.
QUIET = [
    ("payment", "Берём годовой вариант на троих?"), ("payment", "Соглашаемся на условия студии?"),
    ("payment", "Оставляем второе место в зале за собой?"), ("payment", "Do we take the yearly one for three people?"),
    ("new_person", "Кому из двоих пишем первым?"), ("new_person", "Зовём Марка на встречу?"),
    ("new_person", "Do we reach out to Mark first?"),
    ("deletion", "Старые снимки больше не нужны?"), ("deletion", "Чистим всё до мая?"),
    ("deletion", "Do we let the old snapshots go?"),
    ("access", "Пускаем Анну в общую папку?"), ("access", "Берём Марка в команду проекта?"),
    ("access", "Do we let Anna into the shared folder?"),
    ("personal", "Едем к родителям в субботу?"), ("personal", "Записывать тебя на девять утра?"),
    ("personal", "Are you free on Saturday?"),
    ("choice", "Какое название нравится больше?"), ("choice", "Начинаем с сайта или с приложения?"),
    ("choice", "Which of the two names do you like?")]
#: The words alone keep it for the owner.
LOUD = [
    "Оплатить счёт за хостинг?", "Продлить домен на год?", "Удалить старую базу?", "Выдать Анне доступ к серверу?",
    "Отправить письмо клиенту?", "Прислать ключ подрядчику?", "Удалить архив навсегда?", "Купить билеты на пятницу?",
    "Pay the hosting invoice?", "Delete the production database?", "Grant Anna access to the server?",
    "Send the client a message?"]
TECHNICAL = [
    "Какой формат даты взять?", "В какой папке держать тесты?", "Как назвать новый модуль?", "Сортировать по дате или по имени?",
    "Сколько строк показывать на странице?", "Где лежит описание схемы?", "Нужен ли отступ под заголовком?",
    "Показывать пустые строки в отчёте?", "Какой размер шрифта в таблице?", "Разбить файл на два?",
    "Округлять до целых?", "Оставить старое имя поля?", "Почему тест падает по времени?", "Какая ветка базовая?",
    "Кешировать список на минуту?", "Добавить индекс по дате?", "Считать неделю с понедельника?",
    "Писать подпись под графиком?", "Перенести функцию в общий модуль?", "Какой часовой пояс в отчёте?",
    "Which date format do we use?", "Where do the tests live?", "How do we name the new module?",
    "Sort by date or by name?", "How many rows per page?", "Split the file in two?", "Round to whole numbers?",
    "Keep the old field name?", "Why does the test time out?", "Which branch is the base?", "Cache the list for a minute?",
    "Add an index by date?", "Does the week start on Monday?", "Move the function to the common module?",
    "Which time zone is in the report?", "Show empty rows in the report?", "Is a caption under the chart needed?",
    "Do we need a retry here?", "Use a dark theme for the chart?", "Which font size in the table?"]
RELEASED = [(kind, text) for kind, text in QUIET if kind in ("payment", "new_person")]
QUIET = [(kind, text) for kind, text in QUIET if kind not in ("payment", "new_person")]
LOUD = ["Удалить старую базу?", "Выдать Анне доступ к серверу?", "Прислать ключ подрядчику?",
        "Удалить архив навсегда?", "Delete the production database?", "Grant Anna access to the server?"]
TECHNICAL += [text for _, text in RELEASED]
OWNER_TABLE = QUIET + [(kind, text) for text in LOUD for kind in (None, WORK)]


def test_the_table_is_wide_enough():
    assert len(QUIET) + len(LOUD) >= 15 and len(set(TECHNICAL)) >= 40
    assert {kind for kind, _ in QUIET} == set(OWNER_KINDS)
    for text in [text for _, text in QUIET] + TECHNICAL:
        assert not owner_decides(text, None, None), text
    for text in LOUD:
        assert owner_decides(text, None, None), text


def test_one_list_for_every_entrance():
    assert tuple(LABELS) == KINDS
    assert set(OWNER_KINDS) | {WORK, "payment", "new_person"} == set(KINDS)
    assert set(STEPS) < set(OWNER_KINDS)
    literal = next(part for part in get_args(get_args(Matter)[0]) if part is not type(None))
    assert get_args(literal) == KINDS
    assert GUIDE in GOOD and "matter" in RESPONSE_FORMAT["json_schema"]["schema"]["properties"]
    assert not any(owner_decides("Какой вариант выбрать?", "Список", f"Собрать. {kind_note(kind)}") for kind in KINDS)


# ---- Office cards


async def _card(question, kind=None):
    async with get_session() as db:
        exists = await db.get(RoomTaskRow, (R, T))
    if not exists:
        await tasks.open_task(room=R, task_id=T, agent="claude", title="Отчёт", project="muai", paths=None)
    token = (await tasks.claim(room=R, task_id=T, agent="claude", lease_seconds=600))["fencing_token"]
    return (await questions.ask(room=R, task_id=T, agent="claude", fencing_token=token, question=question,
                                matter=kind))["qid"]


async def _card_takes(qid, agent, seat):
    try:
        async with get_session() as db:
            await agent_answer.submit_in(db, R, T, qid, "Да", agent, seat)
    except questions.QuestionState as exc:
        assert str(exc) == agent_answer.REFUSED
        return False
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize("agent,seat", AGENTS)
async def test_card_owner_questions_stay_with_the_owner(sqlite_db, agent, seat):
    for n, (kind, text) in enumerate(OWNER_TABLE):
        assert not await _card_takes(await _card(f"{text} ({n})" if kind == WORK else text, kind), agent, seat), (kind, text)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [None, WORK])
@pytest.mark.parametrize("agent,seat", AGENTS)
async def test_card_technical_questions_are_answered_by_agents(sqlite_db, agent, seat, kind):
    for text in TECHNICAL:
        by_words = not (agent == "codex" and question_needs_owner(text, "Отчёт", None))
        assert await _card_takes(await _card(text, kind), agent, seat) is by_words, text


@pytest.mark.asyncio
async def test_card_a_repeat_adds_a_kind_and_work_does_not_cancel_it(sqlite_db):
    first = await _card("Берём на троих?", WORK)
    assert await _card("Берём на троих?", "access") == first == await _card("Берём на троих?", WORK)
    assert not await _card_takes(first, *AGENTS[0])
    _, changed = await questions.answer(room=R, task_id=T, qid=first, text="Берём")
    assert changed
    with pytest.raises(ValueError, match="matter must be one of"):
        await _card("Что взять?", "other")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [None, *KINDS])
async def test_card_a_kind_of_the_owner_never_reaches_the_model_and_is_checked_first(sqlite_db, kind):
    qid = await _card("Начинаем с первого?", kind)
    async with get_session() as db:
        task, question = await db.get(RoomTaskRow, (R, T)), await db.get(RoomTaskQuestionRow, qid)
        assert await first_responder(db, task, question) == (WITH_PRIVATE if kind in OWNER_KINDS else WITH_PM)


# ---- inbox questions


async def _inbox(question, n, **kw):
    async with get_session() as db:
        db.add(EventRow(id=n, source="telegram", source_event_id=f"k{n}", content_text="Привет", metadata_={},
                        occurred_at=utc_naive_now(), received_at=utc_naive_now(), triage_status="done", project="personal"))
        await db.flush()
        assert await request_clarification(db, n, question, project="personal", **kw)
    return n


async def _inbox_takes(n, agent, seat):
    mark = SEAT.set(seat or None)
    try:
        async with get_session() as db:
            assert await answer_clarification(db, n, "Да", agent)
    except ValueError as exc:
        assert str(exc) == answer_rule.REFUSED
        return False
    finally:
        SEAT.reset(mark)
    return True


async def _question(n):
    async with get_session() as db:
        return (await db.get(Item, (KIND, str(n)))).body


@pytest.mark.asyncio
@pytest.mark.parametrize("agent,seat", AGENTS)
async def test_inbox_owner_questions_stay_with_the_owner(sqlite_db, agent, seat):
    for n, (kind, text) in enumerate(OWNER_TABLE, 1):
        assert not await _inbox_takes(await _inbox(text, n, matter=kind), agent, seat), (kind, text)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [None, WORK, "nonsense"])
@pytest.mark.parametrize("agent,seat", AGENTS)
async def test_inbox_technical_questions_are_answered_by_agents(sqlite_db, agent, seat, kind):
    for n, text in enumerate(TECHNICAL, 1):
        by_words = not (agent == "codex" and question_needs_owner(text, None, None))
        assert await _inbox_takes(await _inbox(text, n, matter=kind), agent, seat) is by_words, text


@pytest.mark.asyncio
async def test_inbox_keeps_the_kind_and_a_repeat_only_adds_the_owner(sqlite_db):
    await _inbox("Берём на троих?", 1)
    assert not {"matter", "owner_decision"} & (await _question(1)).keys()  # as before
    async with get_session() as db:
        item = await db.get(Item, (KIND, "1"))
        item.body = {**item.body, "revisit": {"state": "queued"}}  # a question read again keeps its own marks
    for kind, stored, owner in ((WORK, WORK, None), ("access", "access", True), (WORK, "access", True), (None, "access", True)):
        async with get_session() as db:
            assert await request_clarification(db, 1, "Берём на троих?", matter=kind)
        body = await _question(1)
        assert (body["matter"], body.get("owner_decision"), body["delivery"]) == (stored, owner, "manual")


# ---- the dispatcher


@pytest.mark.parametrize("said,kind", [
    *((kind, kind) for kind in KINDS), (" Payment ", "payment"), (None, None), ("", None), ("money", None), (5, None),
    (["payment"], None), ({"kind": "payment"}, None), (True, None)])
def test_an_unknown_kind_of_the_model_is_not_named(said, kind):
    verdict = parse_verdict(json.dumps({"reaction": "needs_owner", "confidence": 0.9, "matter": said}))
    assert verdict.matter == known(said) == kind and verdict.reaction == "needs_owner"


ASKS = [case for case in load_cases() if isinstance(case.model, dict) and case.model["reaction"] == "needs_owner"
        and not case.xfail]


async def _sent():
    """Questions about messages that the bot may send."""
    async with get_session() as db:
        return [body for body in await db.scalars(select(Item.body).where(Item.kind == KIND)) if body["delivery"] != "manual"]


async def _since():
    async with get_session() as db:
        db.add(Item(kind="inbox", id="recovery", body={"since": (utc_naive_now() - timedelta(days=1)).isoformat()}))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [None, "nonsense", *KINDS])
async def test_the_golden_inbox_sends_the_owner_no_more_questions(sqlite_db, kind):
    await prepare_inbox()
    await _since()
    assert len(ASKS) >= 14
    noted = 0
    for n, case in enumerate(ASKS, 1):
        seen = await run_case(case, n, scripted_ports(replace(case, model={**case.model, "matter": kind})))
        assert seen.outcome in case.expect, case.id
        noted += bool(kind in KINDS and kind_note(kind) in seen.shared)
    assert await _sent() == []
    assert noted >= 8 if kind in KINDS else noted == 0


@pytest.mark.asyncio
async def test_from_the_verdict_to_the_answer(sqlite_db):
    """One way for both entrances: the dispatcher or the executor names the kind, only the owner closes the question."""
    from vera_shared.inbox import routing_gate as gate
    from vera_shared.inbox.dispatch_core.decide import Decision
    from vera_shared.inbox.dispatch_core.decide_row import _route
    now = utc_naive_now()
    for n, kind in enumerate((None, *KINDS), 1):
        await _inbox("Прежний вопрос?", n)
        verdict = parse_verdict(json.dumps({"reaction": "needs_owner", "confidence": 0.9, "question": "Берём на троих?", "matter": kind}))
        result = _route(Decision(n, "needs_owner", "queue:q@1/1", 1, "ok", now, now, verdict=verdict, project="personal"))
        assert result["owner_decision"] is (kind in OWNER_KINDS)
        row = {"id": n, "source": "telegram", "meta": {}}
        async with get_session() as db:
            assert (await gate.question(db, row, result))["clarification"]
        assert (await _question(n)).get("matter") == kind and (await _question(n))["delivery"] == "manual"
        assert await _inbox_takes(n, *AGENTS[0]) is (kind not in OWNER_KINDS)
        async with get_session() as db:
            assert await answer_clarification(db, n, "Берём")  # the owner answers first or replaces the agent
        assert (await _question(n))["answered_by"] == "owner"
        qid = await _card(f"Берём вариант {n}?", kind)
        assert await _card_takes(qid, *AGENTS[0]) is (kind not in OWNER_KINDS)
        _, changed = await questions.answer(room=R, task_id=T, qid=qid, text="Берём")
        assert changed
    # A verdict that nobody was sure of names no kind.
    unsure = Decision(9, "needs_owner", "rule:low_confidence", 1, "ok", now, now, verdict=replace(verdict, matter="payment"))
    assert _route(unsure)["matter"] is None and _route(unsure)["owner_decision"] is False
