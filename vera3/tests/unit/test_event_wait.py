"""An answer «wait for the event» parks the card. Neither the queue nor PM turns it into the same question again."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard import pm_supervision, watchdog_blocked
from dashboard.console import pm_blocks
from dashboard.pm_self_pickup import free_ready_cards
from sqlalchemy import func, select
from test_pm_blocks import (  # noqa: F401
    _block,
    _event,
    _finish,
    _questions,
    _reply,
    _row,
    _run,
    _sent,
    engine,
)
from test_room_inbox_event import ctx
from vera_mcp import room_tools
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import (
    agent_answer,
    block_rules,
    delivered,
    event_wait,
    pm_engine,
)
from vera_shared.office.pm_consent import owner_decides
from vera_shared.office.technical_question import protected_decision
from vera_shared.room import messages, owner_actions, questions, task_queue, tasks
from vera_shared.timeutil import utc_naive_now

LOGIN = ("Способ уже определён и реализован: отдельный коннектор, владельцу передана ровно кнопка подтверждения. Иного способа не нужно. Это ответ о способе, не утверждение, что вход уже состоялся. "
         "Карточку не выдавать повторно. Ждать реальный факт входа, DOT сообщит.")
RECEIPT = ("Да, это уже входит в прямое поручение и не требует ещё одного ответа. DOT самостоятельно проверяет реальный результат после естественного прохода. Не запускать агента повторно ради "
           "статуса. Карточку не закрывать автоматически до подтверждённого факта.")
PASS_OR_RUN = ("Выпуск подтверждён, но карточку закрыть нельзя: приватная проверка ещё не дала результата. "
               "Какой способ выбрать: ждать следующего дневного прохода или запускать приватную проверку вне расписания?")
BANS = "Если какой-то доступ не подтверждён, это блокер по этому этапу, а не повод расширять права."
GIVE_ACCESS = ("Как дать агенту доступ к Пульту для сухой пробы? Нужен способ, которым DOT выполнит два запроса, "
               "либо постоянный доступ агента к Пульту.")
PICK = {"room": "main", "agent": "codex", "project": None, "lease_seconds": 60, "session": None, "account": None}


@pytest.mark.parametrize(("text", "released", "waits"), [
    (LOGIN, False, True), (RECEIPT, True, True), (RECEIPT, False, False),
    ("Исполнителю карточки вход не выполнять, ждать сообщения DOT.", False, True),
    ("Wait for the nightly pass.", False, True),
    ("Ждать не нужно, вход уже есть.", False, False), ("Не ждать.", False, False),
    ("Дождись входа, DOT сообщит.", False, True), ("Подождать до завтра.", False, True),
    ("Ждать входа. Сводку отправь владельцу.", False, False), ("Жди входа, а отчёт напиши сам.", False, False),
    ("Карточку не выдавать, назначь Claude.", False, False), ("Ждать поздно: код уже слит.", False, False),
    ("Ждём от тебя список файлов.", False, False), ("Wait for the page to load.", False, False),
    ("Ждать входа, собери отчёт.", False, False), ("Ждать входа. Метод А.", False, False),
    ("Ждать входа бессмысленно.", False, False), ("Ждать больше никого. Доступ выдан.", False, False),
    ("Wait for login, meanwhile write docs.", False, False), ("Ждать входа, документацию дополни.", False, False),
    ("Ждать подтверждения владельца.", False, False),  # somebody has to ask him
    ("Карточку не выдавать. Ждать входа. Перепиши тест.", False, False),
    ("Ждать не будем, берите вариант Б.", False, False), ("Ждать нет смысла, публикуй.", False, False),
    ("Ждать нельзя.", False, False), ("Теперь ждать не придётся: доступ есть.", False, False),
    ("Дождитесь зелёного CI, слейте PR и закройте карточку.", False, False), ("Wait for CI, merge it.", False, False),
    ("Не выдавать секрет в логах, заменить на маску.", False, False), ("Не выдавать секрет в логах.", False, False),
    ("Вариант Б. Ждать ответа сервера до 30 секунд.", False, False), ("Жди 5 минут и проверь ещё раз.", False, False),
    ("Добавь тест, жди события load.", False, False),
    ("Исправь тест и жди CI.", False, False), ("Ждать CI, затем слить.", False, False),
    ("Продолжай. Не закрывать до подтверждённого факта.", True, False),
    ("Формат ISO.", False, False), (None, False, False)])
def test_only_a_plain_order_to_wait_counts(text, released, waits):
    assert event_wait.says_wait(text, released=released) is waits


@pytest.mark.parametrize("ban", [
    BANS, "Не расширяй права.", "Новых прав не требуется, доступ не выдавать.", "Запрещено удалять базу.", "Do not grant access."])
def test_a_ban_in_the_card_does_not_make_a_choice_the_owners(ban):
    assert not owner_decides(PASS_OR_RUN, "Финансист", ban)


def test_the_card_of_question_136_may_name_the_owner_elsewhere():
    assert not owner_decides(PASS_OR_RUN, "Финансист", (
        f"Новых прав, доступов или секретов не требуется. {BANS} Критерии: доступы не ослаблены. Проверка в проде: "
        "без повторного вопроса владельцу. Владелец не переносил её на прод явно."))


@pytest.mark.parametrize("step", [
    "А. выдать права, Б. не выдавать права", "Не расширять права, но выдать доступ Ивану.",
    "Не удалять архив и удалить базу данных.", "Если не выдать доступ, проба не пройдёт.",
    "Без выдачи доступа проверка невозможна.", "Нельзя не выдать доступ.", "Почему бы не выдать доступ?",
    "Не позже пятницы выдать доступ.", "Не выдавать доступ, отправить токен клиенту.", "Вариант Б: удалить таблицу.",
    "Не удалось выдать доступ подрядчику.", "Не удалось удалить базу старого стенда.",
    "Без выдачи доступа подрядчик простаивает.", "Снять запрет на удаление базы.", "Отменить запрет на удаление базы.",
    "Запрет на удаление данных отменён.", "Без удаления базы миграция упадёт.", "Without granting access the work is blocked.",
    "Если мы не выдадим доступ, работа встанет.", "Если сегодня не выдать доступ подрядчику, сорвём срок.",
    "Пока мы не удалим базу, место не освободится.", "Запрещено удалять базу кроме тестовой: её удалить.",
    "Не выдавать права всем, выдать только подрядчику.", "Варианты: 1) не удалять базу 2) удалить.",
    "Never delete the table unless the owner approves.", "Не предоставлен доступ подрядчику.", "Not granted access to repo.",
    "Не выдавать права самостоятельно, нужно согласие Димы.", "Не удалять базу самостоятельно. Решает владелец.",
    "Доступ не выдавать. Выдать его после согласия Димы.", "Do not grant access yourself. The owner does it.",
    "Не удалять базу (владелец разрешил удалить).", "Не удалять базу прод, стенд удалить.",
    "Не открывать доступ всему миру, открыть одному IP.", "Запрещено удалять базу в рабочие часы.",
    "Не удалять базу. Решает владелец.", "Это не повод расширять права. Расширить их после согласия Димы.",
    "Не удалять базу. Нужно решение Димы.", "Не выдавать доступ. Сначала согласовать с Димой.",
    "Не выдавать доступ. Спросить владельца.", "Не удалять базу. Это решение за владельцем.",
    "Do not delete the database. Ask the owner.", "Не выдавать доступ. Дать его Ивану после решения владельца.",
    "Не удалять базу. Снести её завтра.", "Не удалять базу. Запрет снят.", "Это не повод расширять права. Спросить владельца.",
    "Не удалять базу. Нужно согласие.", "Не удалять базу. Ждать одобрения.", "Не удалять базу нельзя.", "А. не удалять базу. Б. удалить."])
def test_a_real_step_in_the_card_still_goes_to_the_owner(step):
    assert owner_decides("Какой вариант выбрать?", "Отчёт", step)


@pytest.mark.parametrize("question", [
    "Выдать подрядчику доступ к серверу?", "Отправить токен подрядчику?", "Удалить старую базу?", "Удалить архив безвозвратно?"])
def test_a_ban_in_the_card_does_not_open_the_question_itself(question):
    assert owner_decides(question, None, BANS)


async def _asked(text="Как подтвердить событие?", *, released=False, **fields) -> int:
    await _block(reason="изменений в репозитории нет", **fields)
    async with get_session() as db:
        task = await db.get(Task, ("main", "t"))
        if released:
            task.next_action = f"{delivered.MARK}https://github.com/zapleoceo/muai/pull/1, прод abc. Закончи остаток."
        last = await pm_blocks._last_block(db, task)
        await pm_blocks._ask(db, pm_blocks.Found(task, last, last.text, set(), False), text)
        return await db.scalar(select(func.max(Question.qid)))


async def _answer(qid, text, by="dot"):
    return await questions.answer(room="main", task_id="t", qid=qid, text=text, by=by)


async def _waits() -> list[Event]:
    async with get_session() as db:
        return list(await db.scalars(select(Event).where(Event.kind == "waiting").order_by(Event.id)))


async def _said(agent="dot", status="done", body="Вход подтверждён.", session="DOT", reply=True):
    await messages.post_message(
        room="main", message_id=f"m-{agent}-{status}-{session}-{reply}-{len(body)}", from_agent=agent, body=body, task_id="t",
        status=status, from_session=session, in_reply_to=f"pm-event-{(await _waits())[-1].id}" if reply else None)


async def _passes(now=None):
    """Everything that may return a blocked card to the queue or ask about it."""
    now = now or utc_naive_now()
    await free_ready_cards(now)
    await watchdog_blocked.dispatch_blocked(now)
    await pm_supervision.reconcile_office(now)
    await pm_blocks.intake()


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "released"), [(LOGIN, False), (RECEIPT, True)])
async def test_the_answer_parks_the_card_until_the_event(sqlite_db, engine, text, released):  # noqa: F811
    qid = await _asked(released=released)
    await _answer(qid, text)
    row = await _row()
    assert (row.status, row.lease_holder, row.auto_pickup) == ("blocked", None, True)
    assert row.waiting_reason.startswith(event_wait.MARK) and row.waiting_until > utc_naive_now() + timedelta(hours=23)
    [wait] = await _waits()
    assert wait.data["responsible"] == "dot" and wait.data["qid"] == qid
    for _ in range(3):
        await _passes()
    assert await task_queue.next_task(**PICK) is None
    assert (await _row()).status == "blocked"
    assert [q.status for q in await _questions()] == ["acked"] and len(await _waits()) == 1
    # The same answer once more is refused and changes nothing.
    with pytest.raises(questions.QuestionState):
        await _answer(qid, text)
    await _said(status="info", body="Пока смотрю.")
    await _said(agent="codex")
    await _said(session="codex-developer")  # the developers share the account of DOT
    await _said(reply=False, body="Мой PR готов.")
    await _said(body="Проверил: вход ещё не состоялся.")
    await _passes()
    assert (await _row()).status == "blocked"
    await _said()
    await free_ready_cards(utc_naive_now())
    row = await _row()
    assert (row.status, row.waiting_until, row.waiting_reason) == ("open", None, None)
    assert len(await _questions()) == 1
    async with get_session() as db:
        last = await db.scalar(select(Event).where(Event.kind == "watchdog_action").order_by(Event.id.desc()).limit(1))
    assert "Вход подтверждён." in last.text and last.data["block"] == "event"


@pytest.mark.asyncio
async def test_an_expired_check_asks_the_responsible_and_then_the_other_curator(sqlite_db, engine):  # noqa: F811
    await _answer(await _asked(), LOGIN)
    now = utc_naive_now()
    for _ in range(event_wait.SILENT):
        now = (await _row()).waiting_until + timedelta(minutes=3)
        await _passes(now)
        row = await _row()
        assert row.status == "blocked" and row.waiting_until > now
    assert [w.data["responsible"] for w in await _waits()] == ["dot", "dot", "dot", "claude-duet"]
    assert len(await _questions()) == 1
    async with get_session() as db:
        sent = list(await db.scalars(select(Message).where(Message.message_id.startswith("pm-event-")).order_by(Message.id)))
    assert [m.to_agent for m in sent] == ["dot", "dot", "dot", "claude-duet"]
    await _said("claude-duet")
    await free_ready_cards(now)
    assert (await _row()).status == "open"


@pytest.mark.asyncio
async def test_a_pause_of_the_owner_outlives_the_event(sqlite_db, engine):  # noqa: F811
    await _answer(await _asked(), LOGIN)
    await owner_actions.pause_by_owner(room="main", task_id="t", reason="пауза")
    await _said()
    await _passes()
    await _passes((await _row()).waiting_until + timedelta(minutes=3) if (await _row()).waiting_until else None)
    assert (await _row()).status != "open" and await task_queue.next_task(**PICK) is None


@pytest.mark.asyncio
async def test_a_later_word_of_the_owner_ends_the_wait(sqlite_db, engine):  # noqa: F811
    qid = await _asked()
    await _answer(qid, LOGIN)
    await _answer(qid, "Сделай проверку сейчас.", by="owner")
    row = await _row()
    assert (row.status, row.waiting_until) == ("open", None)


@pytest.mark.asyncio
async def test_pm_waits_instead_of_a_question(sqlite_db, engine):  # noqa: F811
    await _asked()
    await _answer((await _questions())[0].qid, "Формат ISO.")
    async with get_session() as db:  # the executor has read the answer and stopped again
        (await db.get(Question, (await _questions())[0].qid)).status = "acked"
    await _block(reason="Приватная проверка у DOT после дневного прохода")
    event = await _event(engine)
    sent = _sent(await pm_blocks.prepare(event))
    assert sent["answered"] == [{"question": "Как подтвердить событие?", "answer": "Формат ISO."}]
    await _finish(await _run(event, _reply("wait", "dot", "DOT проверит чек после дневного прохода")))
    row = await _row()
    assert row.status == "blocked" and row.waiting_reason.startswith(event_wait.MARK)
    await _passes()
    assert len(await _questions()) == 1


@pytest.mark.asyncio
async def test_pm_may_not_wait_for_a_step_of_the_owner(sqlite_db, engine):  # noqa: F811
    await _block(reason="нет доступа")
    await _finish(await _run(await _event(engine), _reply("wait", "dot", "Дмитрий должен выдать доступ к серверу")))
    assert len(await _questions()) == 1 and not await _waits()


@pytest.mark.asyncio
async def test_pm_may_not_hide_a_request_for_access_behind_a_wait(sqlite_db, engine):  # noqa: F811
    await _block(reason="Нужно выдать доступ к серверу, без решения владельца не продолжить")
    await _finish(await _run(await _event(engine), _reply("wait", "dot", "Появится вход на сервер, DOT проверит")))
    assert len(await _questions()) == 1 and not await _waits()


@pytest.mark.asyncio
async def test_a_personal_card_returns_as_before(sqlite_db, engine):  # noqa: F811
    await _answer(await _asked(personal=True), "Ждать ответа врача.", by="owner")
    assert (await _row()).status == "open" and not await _waits()


@pytest.mark.asyncio
async def test_an_order_to_wait_is_no_rule_for_other_cards(sqlite_db, engine):  # noqa: F811
    qid = await _asked()
    await _answer(qid, LOGIN)
    async with get_session() as db:
        assert (await db.get(Item, (block_rules.CASE, str(qid)))).body["state"] == block_rules.ASKED


@pytest.mark.asyncio
async def test_a_live_holder_keeps_his_card(sqlite_db):
    claim = await tasks.claim(room="main", task_id="t", agent="claude", lease_seconds=600)
    asked = await questions.ask(room="main", task_id="t", agent="claude", fencing_token=claim["fencing_token"], question="Дальше?")
    await _answer(asked["qid"], LOGIN)
    row = await _row()
    assert (row.lease_holder, row.waiting_until) == ("claude", None)


async def _close(qid, text="Ждать дневного прохода."):
    return await room_tools.room_post(text, ctx("claude-duet"), status="done", task_id="t",
                                      in_reply_to=pm_engine.request_id(qid, "claude-duet"))


@pytest.mark.asyncio
async def test_a_curator_closes_the_work_choice_with_done(sqlite_db, engine):  # noqa: F811
    qid = await _asked(PASS_OR_RUN)
    async with get_session() as db:
        (await db.get(Task, ("main", "t"))).next_action = BANS
    await _close(qid)
    row = await _row()
    assert (await _questions())[0].status == "acked" and row.waiting_reason.startswith(event_wait.MARK)
    await _passes()  # the reply itself is not the news about the event
    assert (await _row()).status == "blocked"


@pytest.mark.asyncio
async def test_a_reply_of_the_curator_finds_the_card_itself(sqlite_db, engine):  # noqa: F811
    await _answer(await _asked(), LOGIN)
    request = f"pm-event-{(await _waits())[0].id}"
    await room_tools.room_post("Вход подтверждён, карточка ещё не закрыта.", ctx("dot"), status="done", in_reply_to=request)
    await free_ready_cards(utc_naive_now())
    assert (await _row()).status == "blocked"  # the account of DOT without a verified session
    await room_tools.room_post("Вход подтверждён, карточка ещё не закрыта.", ctx("claude-duet"), status="done", in_reply_to=request)
    await free_ready_cards(utc_naive_now())
    assert (await _row()).status == "open"


@pytest.mark.asyncio
async def test_a_question_of_pm_that_asks_for_access_is_refused_by_its_own_check(sqlite_db, engine):  # noqa: F811
    """Question 131: `owner_decides` misses it, the check of PM questions does not."""
    qid = await _asked(GIVE_ACCESS)
    assert not owner_decides(GIVE_ACCESS, None, None) and protected_decision(GIVE_ACCESS)
    with pytest.raises(Exception, match="решает только Дима"):
        await _close(qid)
    with pytest.raises(questions.QuestionState, match="решает только Дима"):
        await agent_answer.submit("main", "t", qid, "Да", "claude-duet")
    assert (await _questions())[0].status == "open"
