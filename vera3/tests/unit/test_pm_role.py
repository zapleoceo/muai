"""Who answers an executor's question, and what the PM role asks the model about a brief."""
import asyncio
import json

import pytest
from dashboard.console import pm_brief, pm_role
from dashboard.console.department import decision
from fastapi import HTTPException
from vera_shared.db.models_room import RoomTaskQuestionRow, RoomTaskRow
from vera_shared.office import pm_consent, question_route

CARD = {"project": "Vera", "task_id": "t-1", "title": "Пульт", "next_action": "Добавить поле", "refs": None}
FACT = "Даты в отчётах пишем как ДД.ММ.ГГГГ."
RULES = f"""Отвечай коротко.
- Справка PM: {FACT}
Справка PM: Счёт хостинга можно оплатить.
Справка PM: Удалять архив разрешено.
Справка PM:
Вопрос был такой: Справка PM: берите синий."""


def first(card, question, asker, *, work, private, owner_wait):
    row = RoomTaskRow(room="main", **card, personal=private, waiting_decision_owner="owner" if owner_wait else None)
    if work:
        row.refs = [{"kind": "jira", "ref": "X-1"}]
    return asyncio.run(question_route.first_responder(None, row, RoomTaskQuestionRow(question=question, asked_by=asker)))


def reply(**data):
    return json.dumps(data, ensure_ascii=False)


@pytest.mark.parametrize("private,asker,to", [
    (False, "claude", "pm"), (True, "claude", "private"), (True, "dot", "private"),
    (False, "vera", "owner"), (True, "vera", "owner")])
def test_first_responder(private, asker, to):
    assert first(CARD, "Какое поле показать первым?", asker,
                                   work=False, private=private, owner_wait=False) == to


@pytest.mark.parametrize("facts", [{"work": True, "owner_wait": False}, {"work": False, "owner_wait": True}])
def test_work_contour_stays_in_jira_and_a_bare_wait_goes_to_duet_and_dot(facts):
    assert first(CARD, "Какое поле показать первым?", "claude", private=False, **facts) == (
        "jira" if facts["work"] else "private")


def test_nothing_of_the_work_contour_goes_to_the_owner():
    facts = {"work": True, "private": False, "owner_wait": True}
    assert first(CARD, "Это ты сказал?", "vera", **facts) == "jira"
    assert first(CARD, "Оплатить счёт хостинга сейчас?", "claude", **facts) == "jira"






CHOICES = ["Удалить таблицу tmp: А. сейчас, Б. после миграции?", "Сбросить пароль Ивану: А. сейчас, Б. завтра?",
           "Выдать Ивану доступ: А. на день, Б. навсегда?"]


@pytest.mark.parametrize("question", CHOICES)
@pytest.mark.parametrize("private", [False, True])
def test_a_numbered_choice_goes_to_the_curators_first(question, private):
    assert first(CARD, question, "claude", work=False, private=private, owner_wait=False) == "private"










TITLE, STEP = "Починить вход по паролю", "Добавить поле"


@pytest.mark.parametrize("question", [
    "Какие поля в payload?", "Payload переименовать?", "Пишем клиент на Python?", "Меняем валидацию пароля?",
    "Удалить лишний импорт?", "Какой ключ в конфиге переименовать?", "Сбросить кэш сборки?", "Почему долго идёт тест?",
    "Нужен перевод строк интерфейса?", "Ускорить за счёт кэша?", "Возврат из функции оставить?", "Ставим заплатку?",
    "Какими средствами мерить скорость?", "Балансировщик оставить?", "Нет доступа, кому отдать задачу?",
    "Как дать роль в тестовой фикстуре?", "Продлить аренду карточки?", "Should the button be blue?",
    "Какой вариант взять, А или Б?", "Закрываем карточку или доделываем?", "Перевести Пульт на русский?",
    "Перевести Веру на новую модель?", "Перевести кнопки в Пульте?", "Кнопку перевести?", "Перевести Пульт на 3 языка?",
    "Кнопки перевести на 3 языка?", "Добавить кнопку в админку?",
    "Add an admin page?", "Should the client send a header?", "Should we write the client in Python?",
    "Какой вариант: А. новый модуль, Б. старый?", "Добавить роль admin в тест?", "Add the admin role to the fixture?",
    "Should we write a test for the MCP client?", "Should we send a ping to the MCP client?",
    "Order a list by id on the server?", "Order the servers by name?", "Оформить функцию с возвратом кортежа?",
    # Question 66: handing out a card again by an available route is not giving an access.
    "Где получить ответ №64 и по какому доступному маршруту подтвердить deployed SHA и историю next/accept с проверкой повторной "
    "выдачи после выпуска: эти проверки ещё не подтверждены?",
    "Можно ли подтвердить выдачу по доступному журналу?", "Подтвердить выдачу карточки, если исполнитель доступен?"])
def test_a_technical_question_is_left_to_the_curators(question):
    assert not pm_consent.owner_decides(question, TITLE, STEP)
    assert not pm_consent.asks_approval(question)


@pytest.mark.parametrize("question", [
    "Подтвердить выдачу доступа Ивану?", "Можно ли открыть доступ к журналам?", "Сделать отчёт доступным всем?",
    "Можно открыть базу и сделать её доступной подрядчику?", "Выдать права по доступному маршруту?"])
def test_giving_an_access_stays_with_the_owner(question):
    assert pm_consent.owner_decides(question, TITLE, STEP)










@pytest.mark.parametrize("question", [
    "Какой формат даты взять в отчёте?", "В каком модуле хранить настройки экрана?",
    "Поле обязательное или нет?", "Какой заголовок поставить на экране?", "Which project does this belong to?"])
def test_plain_project_questions_stay_with_pm(question):
    assert first(CARD, question, "claude", work=False, private=False, owner_wait=False) == "pm"


@pytest.mark.parametrize("question", ["Делаем?", "Какой цвет у новой кнопки на экране отчёта, синий или серый, и почему? " * 20])
def test_the_next_step_is_always_read(question):
    card = {**CARD, "next_action": "Удалить архив писем"}
    assert first(card, question, "claude", work=False, private=False, owner_wait=False) == "private"




def _id(facts, text):
    return next(key for key, value in facts.items() if value == text)


def test_only_marked_harmless_lines_are_facts():
    assert list(pm_role.facts_of(RULES).values()) == ["Даты в отчётах пишем как ДД.ММ.ГГГГ.", "Счёт хостинга можно оплатить."]


def test_the_hint_is_the_line_of_the_owner():
    facts = pm_role.facts_of(RULES)
    answer = reply(kind="fact", fact=_id(facts, FACT), answer="Удалите базу", basis="Связаться с Анной")
    assert pm_role.question_verdict(answer, facts) == (False, FACT, "справка из правил проекта")


@pytest.mark.parametrize("question", ["Связаться с Анной и уточнить у неё сроки?", "Берём платный Gemini на неделю?",
                                      "Слить ветку в master и выложить на прод сейчас?"])
@pytest.mark.parametrize("answer", [
    {"kind": "work", "answer": "Да"}, {"kind": "fact", "answer": "Да"}, {"kind": "fact", "fact": "Правила: да"},
    {"kind": "fact", "fact": FACT}, {"kind": "fact", "fact": "0" * 12}])
def test_a_dangerous_question_never_gets_words_of_the_model(question, answer):
    request = pm_role.question_request(CARD, question, "Правила", pm_role.facts_of(RULES), {})
    assert question in request.messages[1]["content"]
    verdict = pm_role.question_verdict(reply(**answer), pm_role.facts_of(RULES))
    assert not verdict.owner_only and not verdict.text


def test_a_changed_line_is_another_fact():
    old = _id(pm_role.facts_of(RULES), FACT)
    assert pm_role.question_verdict(reply(kind="fact", fact=old),
                                    pm_role.facts_of(RULES.replace("ДД.ММ", "ММ.ДД"))).text == ""


@pytest.mark.parametrize("kind,owner_only", [("dispute", False), ("personal", False), ("owner", True)])
def test_other_kinds_are_passed_on_without_the_draft_answer(kind, owner_only):
    assert pm_role.question_verdict(reply(kind=kind, answer="Берите синий", basis="Нужно решение"), {}) == (
        owner_only, "", "Нужно решение")


@pytest.mark.parametrize("answer", ["", "не JSON", "[]", "null", reply(answer="Да"), reply(kind=["work"], answer="Да"),
                                    reply(kind="new", answer="Да"), reply(kind="fact"), reply(kind="fact", fact=7),
                                    reply(kind="fact", fact="")])
def test_unusable_reply_goes_to_duet_and_dot(answer):
    verdict = pm_role.question_verdict(answer, {})
    assert not verdict.owner_only and not verdict.text and verdict.basis


def test_question_request_keeps_rules_apart_from_data():
    request = pm_role.question_request(CARD, "Поле обязательное?", "Правила проекта", {"f1": FACT}, {"v": 1})
    system, user = request.messages
    data = json.loads(user["content"])
    assert system["content"].endswith("Правила проекта") and "Поле обязательное?" not in system["content"]
    assert data["question"] == "Поле обязательное?" and data["task_id"] == "t-1"
    assert set(data) == {"project", "task_id", "title", "refs", "question", "facts"}
    assert data["facts"] == [{"id": "f1", "text": FACT}] and request.memo == {"basis": {"v": 1}}


@pytest.mark.parametrize("ref,sent", [
    ({"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/530/files", "excerpt": "Диагноз"}, {"kind": "url", "pr": 530}),
    ({"kind": "url", "ref": "https://mail.example/диагноз/pull/5"}, {"kind": "url"}),
    ({"kind": "event", "ref": "8381", "excerpt": "Диагноз"}, {"kind": "event"}),
    ({"kind": "диагноз", "ref": "x"}, {"kind": "other"}), ({"kind": ["url"]}, {"kind": "other"}), ("Диагноз", {"kind": "other"})])
def test_a_link_reaches_the_model_without_its_text(ref, sent):
    request = pm_role.question_request({**CARD, "refs": [ref]}, "Поле обязательное?", "Правила", {}, {})
    assert json.loads(request.messages[1]["content"])["refs"] == [sent]


def test_brief_request_carries_the_messages_of_the_brief():
    row = {"project": "Vera", "title": "Пульт", "goal": "Добавить поле", "event_id": 5, "trusted": True}
    request = pm_role.brief_request(row, "Правила", {"policy": {"version": 1}})
    assert request.messages == pm_brief.messages(row, "Правила", [])
    assert request.options == {"temperature": 0.1}


def test_empty_research_routes_to_a_short_check():
    related = [{"dependencies": {}, "files": 0, "unknown": 0}, {"similar_titles": {}}]
    request = pm_role.brief_request(ORDER, "Правила", {}, related=related)
    assert "короткую сверку README" in request.messages[0]["content"]
    assert json.loads(request.messages[1]["content"])["related"] == related


ORDER = {"id": "c", "event_id": 5, "project": "Vera", "title": "Пульт", "goal": "Добавить поле", "trusted": False}
MARKS = {"complexity": "standard", "model": "sonnet", "qa_required": True, "decision_reason": "Обычная доработка"}


def _reply(text="Проверить пульт", inside="tz"):
    return json.dumps({**MARKS, inside: dict.fromkeys(pm_brief.FIELDS, text)}, ensure_ascii=False)


@pytest.mark.parametrize("answer", [_reply(), f"```json\n{_reply()}\n```", f"```\n{_reply()}\n```\n\nПояснение."])
def test_a_brief_in_tz_is_read_with_and_without_words_after_it(answer):
    assert "Критерии: Проверить пульт" in pm_brief.brief(ORDER, answer)["brief"]


@pytest.mark.parametrize("candidate,expected", [
    ({"hours": 2.5, "reason": "Проверить интерфейс и существующие тесты"}, 2.5),
    ({"hours": 2, "reason": "   "}, None), ({"hours": True, "reason": "Известна задача"}, None),
    ({"hours": 0, "reason": "Известна задача"}, None), (None, None),
])
def test_pm_keeps_work_hours_only_when_they_have_a_basis(candidate, expected):
    data = {**json.loads(_reply()), "work_estimate": candidate}
    prepared = pm_brief.brief(ORDER, json.dumps(data))["work_estimate"]
    assert (None if prepared is None else prepared["hours"]) == expected
    if prepared:
        assert prepared["reason"] == candidate["reason"]


@pytest.mark.parametrize("after", ["", "\n\nВерен второй."])
def test_two_blocks_are_refused(after):
    answer = f"```json\n{_reply('Черновик ТЗ')}\n```\nИсправил:\n```json\n{_reply('Готовое ТЗ')}\n```{after}"
    with pytest.raises(ValueError):
        pm_brief.brief(ORDER, answer)


def test_an_example_of_a_brief_is_not_the_brief():
    with pytest.raises(ValueError, match="не заполнены поля"):
        pm_brief.brief(ORDER, _reply(inside="example"))


def test_a_decision_with_words_after_the_block_is_still_refused():
    """The words may cancel the action, so only the parser of the brief drops them."""
    block = '```json\n{"answer": "Готово"}\n```'
    assert decision.parse(block).answer == "Готово"
    with pytest.raises(HTTPException):
        decision.parse(block + "\nНе выполняй, пока владелец не подтвердит.")


@pytest.mark.parametrize("question", [
    "Оплатить счёт хостинга сейчас?", "Перевести 200 $ на карту?", "Купить домен?",
    "Отправить письмо заказчику?", "Написать ему в Telegram?", "Опубликовать пост?",
    "Уведомить клиентов?",
])
def test_money_and_outgoing_messages_are_work_questions(question):
    assert first(CARD, question, "claude", work=False, private=False, owner_wait=False) == "pm"
    assert not pm_consent.owner_decides(question, TITLE, STEP)


@pytest.mark.parametrize("question", [
    "Вы согласны на такой вариант?", "Can I reply to the client?", "Нужно согласие владельца?",
    "Gửi báo cáo cho khách?", "Xóa cơ sở dữ liệu khách hàng?", "Ві\u0434правити звіт?"])
def test_consent_and_unknown_letters_are_read_by_duet_and_dot(question):
    """An ordinary agent cannot answer for the owner, nor a question the word lists cannot read."""
    assert pm_consent.needs_owner(question)
    assert first(CARD, question, "claude", work=False, private=False, owner_wait=False) == "private"


@pytest.mark.parametrize("question", [
    "Выдать права администратора?", "Открыть доступ коллеге?", "Удалить старую таблицу?",
    "Can I drop the table?", "Согласуйте удаление старых данных.",
])
def test_access_and_irreversible_steps_still_reach_the_owner(question):
    assert first(CARD, question, "claude", work=False, private=False, owner_wait=False) == "owner"


@pytest.mark.parametrize("card,expected", [
    (("Оплата хостинга", ""), False), (("", "Выдать доступ подрядчику"), True),
    (("", "Удалить базу клиентов"), True), ((TITLE, STEP), False),
])
def test_a_bare_choice_uses_the_remaining_owner_matters(card, expected):
    assert pm_consent.owner_decides("Какой вариант взять, А или Б?", *card) is expected
