"""Who answers an executor's question, and the split of cards between the old PM and the role."""
import json

import pytest
from dashboard.console import pm_brief, pm_role
from vera_shared.room.questions import MAX_ANSWER_CHARS

CARD = {"project": "Vera", "task_id": "t-1", "title": "Пульт", "next_action": "Добавить поле", "refs": None}


def reply(**data):
    return json.dumps(data, ensure_ascii=False)


@pytest.mark.parametrize("project,asker,to", [
    ("Vera", "claude", "pm"), (None, "codex", "pm"), ("Семья", "claude", "private"),
    ("personal", "dot", "private"), ("Vera", "vera", "owner"), ("personal", "vera", "owner")])
def test_first_responder(project, asker, to):
    assert pm_role.first_responder(project, asker) == to


def test_pm_answers_a_work_question():
    verdict = pm_role.question_verdict(reply(kind="work", answer=" Поле обязательное ", basis="ТЗ карточки"))
    assert verdict == ("pm", "Поле обязательное", "ТЗ карточки")


@pytest.mark.parametrize("kind,to", [("dispute", "private"), ("personal", "private"), ("owner", "owner")])
def test_other_kinds_are_passed_on_without_the_draft_answer(kind, to):
    assert pm_role.question_verdict(reply(kind=kind, answer="Да, платите", basis="Нужно решение")) == (
        to, "", "Нужно решение")


@pytest.mark.parametrize("answer", ["", "не JSON", "[]", "null", reply(answer="Да"), reply(kind=["work"], answer="Да"),
                                    reply(kind="new", answer="Да"), reply(kind="work"), reply(kind="work", answer=7),
                                    reply(kind="work", answer="я" * (MAX_ANSWER_CHARS + 1))])
def test_unusable_reply_goes_to_the_owner(answer):
    verdict = pm_role.question_verdict(answer)
    assert verdict.to == "owner" and not verdict.text and verdict.basis


def test_question_request_keeps_rules_apart_from_data():
    earlier = [{"question": "Какой цвет?", "answers": [{"text": "Синий"}]}]
    request = pm_role.question_request(CARD, "Поле обязательное?", earlier, "Правила проекта", {"version": 3})
    system, user = request.messages
    data = json.loads(user["content"])
    assert system["content"].endswith("Правила проекта") and "Поле обязательное?" not in system["content"]
    assert data["question"] == "Поле обязательное?" and data["task_id"] == "t-1"
    assert data["earlier"] == [{"question": "Какой цвет?", "answers": ["Синий"]}]
    assert request.memo == {"policy": {"version": 3}}


def test_brief_request_is_the_request_of_the_queue():
    row = {"project": "Vera", "title": "Пульт", "goal": "Добавить поле", "event_id": 5, "trusted": True}
    request = pm_role.brief_request(row, "Правила", {"version": 1}, [])
    assert request.messages == pm_brief.messages(row, "Правила", [])
    assert request.options == {"temperature": 0.1}


@pytest.mark.parametrize("row,old", [
    ({}, False), ({"broker_key": None}, False), ({"broker_key": "k", "brief": None}, True),
    ({"broker_key": "k", "broker_job": 7}, True), ({"broker_key": "k", "brief": "ТЗ"}, False)])
def test_only_a_reserved_turn_stays_with_the_old_pm(row, old):
    assert pm_role.old_pm_finishes(row) is old
