"""A step that the card forbids does not make a work choice the owner's. Any doubt leaves the choice with him."""
from __future__ import annotations

import pytest
from sqlalchemy import select
from test_pm_blocks import _block
from test_room_inbox_event import ctx
from vera_mcp import room_tools
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import agent_answer, pm_engine
from vera_shared.office.pm_consent import owner_decides
from vera_shared.office.technical_question import protected_decision
from vera_shared.room import questions

PASS_OR_RUN = ("Выпуск подтверждён, но карточку закрыть нельзя: приватная проверка ещё не дала результата. "
               "Какой способ выбрать: ждать следующего дневного прохода или запускать приватную проверку вне расписания?")
BANS = "Если какой-то доступ не подтверждён, это блокер по этому этапу, а не повод расширять права."
GIVE_ACCESS = ("Как дать агенту доступ к Пульту для сухой пробы? Нужен способ, которым DOT выполнит два запроса, "
               "либо постоянный доступ агента к Пульту.")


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


async def _asked(text: str, step: str) -> int:
    """A question of PM on a card with this brief."""
    await _block(reason="изменений в репозитории нет")
    async with get_session() as db:
        (await db.get(Task, ("main", "t"))).next_action = step
        question = Question(room="main", task_id="t", asked_by=pm_engine.PM, question=text, status="open")
        db.add(question)
        await db.flush()
        return question.qid


async def _close(qid: int) -> None:
    await room_tools.room_post("Ждать дневного прохода.", ctx("claude-duet"), status="done", task_id="t",
                               in_reply_to=pm_engine.request_id(qid, "claude-duet"))


async def _status(qid: int) -> str:
    async with get_session() as db:
        return await db.scalar(select(Question.status).where(Question.qid == qid))


@pytest.mark.asyncio
async def test_a_curator_closes_the_work_choice_with_done(sqlite_db):
    """Question 136: the reply with status=done was refused because of the ban in the card."""
    qid = await _asked(PASS_OR_RUN, BANS)
    await _close(qid)
    assert await _status(qid) != "open"


@pytest.mark.asyncio
@pytest.mark.parametrize(("question", "step"), [
    (PASS_OR_RUN, "Не выдавать доступ. Спросить владельца."), (PASS_OR_RUN, "Вариант Б: удалить таблицу."),
    (GIVE_ACCESS, BANS)])
async def test_a_matter_of_the_owner_is_refused_to_a_curator(sqlite_db, question, step):
    qid = await _asked(question, step)
    with pytest.raises(Exception, match="решает только Дима"):
        await _close(qid)
    with pytest.raises(questions.QuestionState, match="решает только Дима"):
        await agent_answer.submit("main", "t", qid, "Да", "claude-duet")
    assert await _status(qid) == "open"


def test_a_question_of_pm_that_names_access_has_its_own_check():
    """Question 131: `owner_decides` misses it, `protected_decision` does not. PR 1750 touched neither."""
    assert not owner_decides(GIVE_ACCESS, None, None) and protected_decision(GIVE_ACCESS)
