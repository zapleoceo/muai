"""Who answers an executor's question, and the split of cards between the old PM and the role."""
import json

import pytest
from dashboard.console import pm_brief, pm_role
from vera_shared.room.questions import MAX_ANSWER_CHARS

CARD = {"project": "Vera", "task_id": "t-1", "title": "Пульт", "next_action": "Добавить поле", "refs": None}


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
    assert pm_role.first_responder(CARD, question, "claude", work=False, private=False, owner_wait=False) == "owner"


@pytest.mark.parametrize("question", [
    "Какой формат даты взять в отчёте?", "В каком модуле хранить настройки экрана?",
    "Поле обязательное или нет?", "Какой заголовок поставить на экране?", "Which project does this belong to?"])
def test_plain_project_questions_stay_with_pm(question):
    assert pm_role.first_responder(CARD, question, "claude", work=False, private=False, owner_wait=False) == "pm"


def test_a_short_question_is_read_with_the_next_step():
    card = {**CARD, "next_action": "Удалить архив писем"}
    assert pm_role.first_responder(card, "Делаем?", "claude", work=False, private=False, owner_wait=False) == "owner"
    assert pm_role.first_responder({**card, "title": "Оплата хостинга"}, "Какой цвет у новой кнопки на экране?",
                                   "claude", work=False, private=False, owner_wait=False) == "owner"


@pytest.mark.parametrize("text,basis", [("Да, удаляйте", "ТЗ"), ("Берите синий", "Владелец одобрил"),
                                        ("Отправьте письмо", "ТЗ")])
def test_the_answer_is_checked_again_after_the_model(text, basis):
    verdict = pm_role.question_verdict(reply(kind="work", answer=text, basis=basis))
    assert verdict.to == "owner" and not verdict.text


def test_pm_answers_a_work_question():
    verdict = pm_role.question_verdict(reply(kind="work", answer=" Поле обязательное ", basis="ТЗ карточки"))
    assert verdict == ("pm", "Поле обязательное", "ТЗ карточки")


@pytest.mark.parametrize("kind,to", [("dispute", "private"), ("personal", "private"), ("owner", "owner")])
def test_other_kinds_are_passed_on_without_the_draft_answer(kind, to):
    assert pm_role.question_verdict(reply(kind=kind, answer="Берите синий", basis="Нужно решение")) == (
        to, "", "Нужно решение")


@pytest.mark.parametrize("answer", ["", "не JSON", "[]", "null", reply(answer="Да"), reply(kind=["work"], answer="Да"),
                                    reply(kind="new", answer="Да"), reply(kind="work"), reply(kind="work", answer=7),
                                    reply(kind="work", answer="я" * (MAX_ANSWER_CHARS + 1))])
def test_unusable_reply_goes_to_the_owner(answer):
    verdict = pm_role.question_verdict(answer)
    assert verdict.to == "owner" and not verdict.text and verdict.basis


def test_question_request_keeps_rules_apart_from_data():
    earlier = [{"question": "Какой цвет?", "answers": [{"text": "Синий"}]}]
    request = pm_role.question_request(CARD, "Поле обязательное?", earlier, "Правила проекта")
    system, user = request.messages
    data = json.loads(user["content"])
    assert system["content"].endswith("Правила проекта") and "Поле обязательное?" not in system["content"]
    assert data["question"] == "Поле обязательное?" and data["task_id"] == "t-1"
    assert data["earlier"] == [{"question": "Какой цвет?", "answers": ["Синий"]}]


@pytest.mark.parametrize("ref,sent", [
    ({"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/530/files", "excerpt": "Диагноз"}, {"kind": "url", "pr": 530}),
    ({"kind": "url", "ref": "https://mail.example/диагноз/pull/5"}, {"kind": "url"}),
    ({"kind": "event", "ref": "8381", "excerpt": "Диагноз"}, {"kind": "event"}),
    ({"kind": "диагноз", "ref": "x"}, {"kind": "other"}), ({"kind": ["url"]}, {"kind": "other"}), ("Диагноз", {"kind": "other"})])
def test_a_link_reaches_the_model_without_its_text(ref, sent):
    request = pm_role.question_request({**CARD, "refs": [ref]}, "Поле обязательное?", [], "Правила")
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
