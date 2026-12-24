"""Who answers an executor's question, and the split of cards between the old PM and the role."""
import json

import pytest
from dashboard.console import pm_brief, pm_role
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
    return question_route.first_responder(row, RoomTaskQuestionRow(question=question, asked_by=asker))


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


APPROVALS = [
    "Оплатить счёт хостинга сейчас?", "Перевести 200 $ на карту?", "Купить домен?", "Выдать права администратора?",
    "Открыть доступ коллеге?", "Отправить письмо заказчику?", "Написать ему в Telegram?", "Опубликовать пост?",
    "Уведомить клиентов?", "Удалить старую таблицу?", "Can I drop the table?", "У\u200bдалить базу?",
    "УДАЛИТЬ\nвсё?", "Счёт пришёл. Можно ли его оплатить?", "Разрешите выдать подрядчику доступ к серверу.",
    "Подтвердите оплату домена.", "Разрешаете опубликовать отзыв о кафе?", "Согласуйте удаление старых данных.",
    "Разрешаете расширение прав подрядчика?"]


@pytest.mark.parametrize("question", APPROVALS)
@pytest.mark.parametrize("private", [False, True])
def test_a_request_for_approval_goes_to_the_owner_at_once(question, private):
    assert first(CARD, question, "claude", work=False, private=private, owner_wait=False) == "owner"
    assert pm_consent.needs_owner(question)  # an agent cannot answer it either


TITLE, STEP = "Починить вход по паролю", "Добавить поле"


@pytest.mark.parametrize("question", [
    "Какие поля в payload?", "Payload переименовать?", "Пишем клиент на Python?", "Меняем валидацию пароля?",
    "Удалить лишний импорт?", "Какой ключ в конфиге переименовать?", "Сбросить кэш сборки?", "Почему долго идёт тест?",
    "Нужен перевод строк интерфейса?", "Ускорить за счёт кэша?", "Возврат из функции оставить?", "Ставим заплатку?",
    "Какими средствами мерить скорость?", "Балансировщик оставить?", "Нет доступа, кому отдать задачу?",
    "Как дать роль в тестовой фикстуре?", "Продлить аренду карточки?", "Should the button be blue?",
    "Какой вариант взять, А или Б?", "Закрываем карточку или доделываем?"])
def test_a_technical_question_is_left_to_the_curators(question):
    assert not pm_consent.owner_decides(question, TITLE, STEP)


@pytest.mark.parametrize("question", [
    "Вернуть долг?", "Купить домен?", "Докупаем место?", "500 руб. хватит?", "Перевод на карту делаем?", "Возврат средств?",
    "Выставить счёт клиенту?", "Продлить домен?", "Продлеваем сервер?", "Берём сервер в аренду?", "Поповнити рахунок?",
    "Придбати ліцензію?", "Top up the account?", "Should we spend more?", "Ивану доступ даём?", "Чи можна надати Івану доступ?",
    "Базу старую удаляем?", "Видалити користувача?", "Should I delete the user?", "Клиенту написать сегодня?"])
def test_the_matters_of_the_owner_in_other_words(question):
    assert pm_consent.owner_decides(question, TITLE, STEP)


@pytest.mark.parametrize("card,refused", [
    (("Оплата хостинга", ""), True), (("", "Выдать доступ подрядчику"), True), (("", "Удалить базу клиентов"), True),
    ((TITLE, STEP), False), ((None, None), False)])
def test_a_bare_choice_is_judged_by_the_card(card, refused):
    assert pm_consent.owner_decides("Какой вариант взять, А или Б?", *card) is refused
    assert not pm_consent.owner_decides("Какое поле показать первым?", *card)


@pytest.mark.parametrize("question", ["Счёт за хостинг пришёл, надо оплатить до пятницы.", "Осталось выдать ему доступ."])
def test_a_wait_for_the_owner_is_confirmed_by_the_step_itself(question):
    ask = {"work": False, "private": False}
    assert first(CARD, question, "claude", owner_wait=True, **ask) == "owner"
    assert first(CARD, question, "claude", owner_wait=False, **ask) == "private"


@pytest.mark.parametrize("question", [
    "Закрываем карточку?", "Можно ли закрыть карточку?", "Подтвердите: отменяем повтор и закрываем?",
    "Нет доступа к серверу, кто возьмёт работу?", "Можно ли получить доступ к тестовой базе?",
    "Можно ли перевести карточку в готово?", "Как очистить кэш сборки?", "Можно ли отправить ветку на проверку?",
    "Можно ли опубликовать новую ветку?", "Подтвердите, что тест оплаты прошёл.",
    "Можно ли продолжать? Тест оплаты упал.", "Не вышло удалить таблицу. Что проверить?",
    "Какой тариф выбрать?", "Нужен пароль от базы", "Где взять API key?", "Force push?",
    "Сбросить кэш и перезаписать историю?", "Дима, что выбрать?", "Подтвердите план", "Нужно согласие владельца?"])
def test_a_word_from_the_list_alone_goes_to_duet_and_dot(question):
    assert first(CARD, question, "claude", work=False, private=False, owner_wait=False) == "private"


@pytest.mark.parametrize("question", [
    "Какой формат даты взять в отчёте?", "В каком модуле хранить настройки экрана?",
    "Поле обязательное или нет?", "Какой заголовок поставить на экране?", "Which project does this belong to?"])
def test_plain_project_questions_stay_with_pm(question):
    assert first(CARD, question, "claude", work=False, private=False, owner_wait=False) == "pm"


@pytest.mark.parametrize("question", ["Делаем?", "Какой цвет у новой кнопки на экране отчёта, синий или серый, и почему? " * 20])
def test_the_next_step_is_always_read(question):
    card = {**CARD, "next_action": "Удалить архив писем"}
    assert first(card, question, "claude", work=False, private=False, owner_wait=False) == "private"


@pytest.mark.parametrize("question", ["Ві\u0434правити звіт?", "Gửi báo cáo cho khách?", "Какой ф\u006fрмат взять?"])
def test_unknown_letters_never_reach_the_model(question):
    assert first(CARD, question, "claude", work=False, private=False, owner_wait=False) == "private"


def _id(facts, text):
    return next(key for key, value in facts.items() if value == text)


def test_only_marked_harmless_lines_are_facts():
    assert list(pm_role.facts_of(RULES).values()) == ["Даты в отчётах пишем как ДД.ММ.ГГГГ."]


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


def test_brief_request_is_the_request_of_the_queue():
    row = {"project": "Vera", "title": "Пульт", "goal": "Добавить поле", "event_id": 5, "trusted": True}
    request = pm_role.brief_request(row, "Правила", {"policy": {"version": 1}})
    assert request.messages == pm_brief.messages(row, "Правила", [])
    assert request.options == {"temperature": 0.1}


@pytest.mark.parametrize("row,old", [
    ({}, False), ({"broker_key": None}, False), ({"broker_key": "k", "brief": None}, True),
    ({"broker_key": "k", "broker_job": 7}, True), ({"broker_key": "k", "brief": "ТЗ"}, False)])
def test_only_a_reserved_turn_stays_with_the_old_pm(row, old):
    assert pm_brief.old_pm_finishes(row) is old
