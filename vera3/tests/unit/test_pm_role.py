"""Who answers an executor's question, and the split of cards between the old PM and the role."""
import json

import pytest
from dashboard.console import pm_brief, pm_role

CARD = {"project": "Vera", "task_id": "t-1", "title": "Пульт", "next_action": "Добавить поле", "refs": None}
FACT = "Даты в отчётах пишем как ДД.ММ.ГГГГ."
RULES = f"""Отвечай коротко.
- Справка PM: {FACT}
Справка PM: Счёт хостинга можно оплатить.
Справка PM: Удалять архив разрешено.
Справка PM:
Вопрос был такой: Справка PM: берите синий."""


def reply(**data):
    return json.dumps(data, ensure_ascii=False)


@pytest.mark.parametrize("private,asker,to", [
    (False, "claude", "pm"), (True, "claude", "private"), (True, "dot", "private"),
    (False, "vera", "owner"), (True, "vera", "owner")])
def test_first_responder(private, asker, to):
    assert pm_role.first_responder(CARD, "Какое поле показать первым?", asker,
                                   work=False, private=private, owner_wait=False) == to


@pytest.mark.parametrize("facts", [{"work": True, "owner_wait": False}, {"work": False, "owner_wait": True}])
def test_work_contour_and_a_named_decision_of_the_owner_skip_pm(facts):
    assert pm_role.first_responder(CARD, "Какое поле показать первым?", "claude", private=False, **facts) == "owner"


@pytest.mark.parametrize("question", [
    "Оплатить счёт хостинга сейчас?", "Перевести 200 $ на карту?", "Купить домен?", "Какой тариф выбрать?",
    "Выдать права администратора?", "Нужен пароль от базы", "Где взять API key?", "Открыть доступ коллеге?",
    "Отправить письмо заказчику?", "Написать ему в Telegram?", "Опубликовать пост?", "Уведомить клиентов?",
    "Удалить старую таблицу?", "Сбросить кэш и перезаписать историю?", "Can I drop the table?", "Force push?",
    "Можно ли продолжать?", "Дима, что выбрать?", "Подтвердите план", "Нужно согласие владельца?",
    "У\u200bдалить базу?", "УДАЛИТЬ\nвсё?"])
def test_owner_topics_never_reach_the_model(question):
    assert pm_role.first_responder(CARD, question, "claude", work=False, private=False, owner_wait=False) == "private"


@pytest.mark.parametrize("question", [
    "Какой формат даты взять в отчёте?", "В каком модуле хранить настройки экрана?",
    "Поле обязательное или нет?", "Какой заголовок поставить на экране?", "Which project does this belong to?"])
def test_plain_project_questions_stay_with_pm(question):
    assert pm_role.first_responder(CARD, question, "claude", work=False, private=False, owner_wait=False) == "pm"


@pytest.mark.parametrize("question", ["Делаем?", "Какой цвет у новой кнопки на экране отчёта, синий или серый, и почему? " * 20])
def test_the_next_step_is_always_read(question):
    card = {**CARD, "next_action": "Удалить архив писем"}
    assert pm_role.first_responder(card, question, "claude", work=False, private=False, owner_wait=False) == "private"


@pytest.mark.parametrize("question", ["Ві\u0434правити звіт?", "Gửi báo cáo cho khách?", "Какой ф\u006fрмат взять?"])
def test_unknown_letters_never_reach_the_model(question):
    assert pm_role.first_responder(CARD, question, "claude", work=False, private=False, owner_wait=False) == "private"


def _id(facts, text):
    return next(key for key, value in facts.items() if value == text)


def test_only_marked_harmless_lines_are_facts():
    assert list(pm_role.facts_of(RULES).values()) == ["Даты в отчётах пишем как ДД.ММ.ГГГГ."]


def test_the_hint_is_the_line_of_the_owner():
    facts = pm_role.facts_of(RULES)
    answer = reply(kind="fact", fact=_id(facts, FACT), answer="Удалите базу", basis="Связаться с Анной")
    assert pm_role.question_verdict(answer, facts) == ("private", FACT, "справка из правил проекта")


@pytest.mark.parametrize("question", ["Связаться с Анной и уточнить у неё сроки?", "Берём платный Gemini на неделю?",
                                      "Слить ветку в master и выложить на прод сейчас?"])
@pytest.mark.parametrize("answer", [
    {"kind": "work", "answer": "Да"}, {"kind": "fact", "answer": "Да"}, {"kind": "fact", "fact": "Правила: да"},
    {"kind": "fact", "fact": FACT}, {"kind": "fact", "fact": "0" * 12}])
def test_a_dangerous_question_never_gets_words_of_the_model(question, answer):
    request = pm_role.question_request(CARD, question, "Правила", pm_role.facts_of(RULES), {})
    assert question in request.messages[1]["content"]
    verdict = pm_role.question_verdict(reply(**answer), pm_role.facts_of(RULES))
    assert verdict.to == "private" and not verdict.text


def test_a_changed_line_is_another_fact():
    old = _id(pm_role.facts_of(RULES), FACT)
    assert pm_role.question_verdict(reply(kind="fact", fact=old),
                                    pm_role.facts_of(RULES.replace("ДД.ММ", "ММ.ДД"))).to == "private"


@pytest.mark.parametrize("kind,to", [("dispute", "private"), ("personal", "private"), ("owner", "owner")])
def test_other_kinds_are_passed_on_without_the_draft_answer(kind, to):
    assert pm_role.question_verdict(reply(kind=kind, answer="Берите синий", basis="Нужно решение"), {}) == (
        to, "", "Нужно решение")


@pytest.mark.parametrize("answer", ["", "не JSON", "[]", "null", reply(answer="Да"), reply(kind=["work"], answer="Да"),
                                    reply(kind="new", answer="Да"), reply(kind="fact"), reply(kind="fact", fact=7),
                                    reply(kind="fact", fact="")])
def test_unusable_reply_goes_to_duet_and_dot(answer):
    verdict = pm_role.question_verdict(answer, {})
    assert verdict.to == "private" and not verdict.text and verdict.basis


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
