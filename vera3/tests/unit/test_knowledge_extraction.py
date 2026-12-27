"""Факты из события: правила решений и разбор ответа модели. Модель поддельная."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime

import pytest
from vera_shared.knowledge import model_facts as facts_module
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.extraction import (
    MAX_QUESTION,
    MAX_VALUE,
    RULE,
    UNMARKED_RULE,
    EventContext,
    Question,
    kept_out,
    rule_facts,
)
from vera_shared.knowledge.facts import Fact, FactStatus
from vera_shared.knowledge.facts_repo import next_versions
from vera_shared.knowledge.model_facts import (
    MAX_FACTS,
    BadAnswer,
    model_facts,
    parse_facts,
)
from vera_shared.knowledge.queue import Change, Mutation, SourceRef

DAY = datetime(2026, 12, 24, 10)
WORK, HOME = EventContext("veranda", 5), EventContext("family", 5)


def _view(text: str = "Решили закупать кофе у другого поставщика", *signals: tuple[str, str]) -> EventView:
    return EventView(row_id=1, source="vera_chat", account="me", event_id="tg:1:1", status="done", occurred_at=DAY,
                     text=text, triage={"signals": [{"type": t, "summary": s} for t, s in signals]})


def _mutation(view: EventView) -> Mutation:
    return Mutation(view.ref, Change.NEW, 3)


def _answer(*items: dict) -> str:
    base = {"kind": "decision", "attribute": "решение", "value": "Кофе у другого поставщика", "unit": None,
            "quote": "решили  закупать кофе"}
    return json.dumps({"facts": [{**base, **item} for item in items]}, ensure_ascii=False)


@pytest.mark.parametrize(("context", "topic"), [
    (WORK, "project:veranda"), (HOME, None), (EventContext("veranda", 5, personal=True), None), (EventContext("other", 5), "entity:5"),
    (EventContext("unknown", None), None), (EventContext("family", None), None)])
def test_the_topic_is_a_work_project_or_the_author(context, topic):
    assert context.topic == topic


def test_a_decision_becomes_a_proposed_fact_of_its_event():
    view = _view("Решили сменить поставщика", ("decision", "Выбран новый поставщик"), ("task", "Позвонить"),
                 ("decision", "Отказ от старого договора"))
    facts = rule_facts(view, WORK, _mutation(view))
    assert [(f.entity_id, f.attribute, f.value) for f in facts] == [
        ("project:veranda", "решение", "Выбран новый поставщик"), ("project:veranda", "решение 2", "Отказ от старого договора")]
    assert {(f.source, f.seq, f.status, f.valid_from, f.author) for f in facts} == {
        (view.ref, 3, FactStatus.PROPOSED, DAY, "entity:5")}


def test_no_fact_without_the_signal_the_word_or_a_topic():
    said = _view("Решили сменить поставщика", ("decision", "Выбран новый поставщик"))
    for view, context in ((_view("Решили сменить поставщика"), WORK),
                          (_view("Может, сменим поставщика", ("decision", "Выбран новый поставщик")), WORK),
                          (said, EventContext())):
        assert rule_facts(view, context, _mutation(view)) == []


def test_a_summary_with_a_number_the_event_does_not_have_is_dropped():
    view = _view("Решили поднять цену до 1 200 000", ("decision", "Утверждена цена 1200000"), ("decision", "Утверждена цена 1300000"),
                 ("decision", "Утверждена цена 1200000 " + "а" * (MAX_VALUE - 26) + " 1200000"))
    assert [f.value for f in rule_facts(view, WORK, _mutation(view))] == ["Утверждена цена 1200000"], "и обрезанное число тоже"


@pytest.mark.parametrize(("summary", "kept"), [
    ("Решено закупать кофе у другого поставщика", True), ("Договорились о гибком графике", True), ("Отказ от бумажных меню", True),
    ("Использовать общий прайс", True), ("Не хранить черновики", True), ("Утверждён новый график", True),
    ("Запрет на курение в зале", True), ("Agreed to close on Mondays", True),
    ("Реализован импорт, проверен и выложен", False), ("Завершена задача по меню, решение принято", False),
    ("Обновлён прайс", False), ("Меню стало длиннее", False), ("Реализация общего прайса", False), ("Deployed the approved menu", False)])
def test_a_report_of_work_is_not_a_decision(summary, kept):
    view = _view("Решили по меню", ("decision", summary))
    assert bool(rule_facts(view, WORK, _mutation(view))) is kept


def _asked(text: str, context: EventContext = WORK) -> Question:
    return Question(SourceRef("vera_chat", "me", "tg:1:0", "q1"), text, context)


@pytest.mark.parametrize(("said", "word"), [("Да", "да"), ("нет!", "нет"), ("ага", "да"), ("No", "нет")])
def test_yes_or_no_is_a_fact_only_together_with_its_question(said, word):
    view, asked = _view(said), _asked("Привет. Едем в четверг?")
    [fact] = rule_facts(view, WORK, _mutation(view), asked, 9)
    assert (fact.attribute, fact.value) == ("ответ", f"Едем в четверг? — {word}")
    assert (fact.question, fact.rule, fact.run_id, fact.source) == (asked.ref, RULE, 9, view.ref)
    assert rule_facts(view, WORK, _mutation(view)) == []


def test_an_unclear_answer_is_not_recorded():
    for said, question in (("Да", "Едем? Или остаёмся?"), ("Может быть", "Едем?"), ("Да", "Едем.")):
        view = _view(said)
        assert rule_facts(view, WORK, _mutation(view), _asked(question)) == []


def test_a_long_question_is_cut_between_words():
    view = _view("Да")
    [fact] = rule_facts(view, WORK, _mutation(view), _asked("9" * 9 + " а" * (MAX_QUESTION // 2 - 1) + "б?"))
    assert "9" not in fact.value and fact.value.startswith("…") and fact.value.endswith("б? — да")


@pytest.mark.parametrize(("context", "question"), [
    (EventContext("veranda", 5, personal=True), None), (HOME, None),
    (WORK, _asked("Едем?", EventContext("veranda", 5, personal=True))), (WORK, _asked("Едем?", HOME))])
def test_personal_gives_no_fact_at_all(context, question):
    view = _view("Решили ехать", ("decision", "Решено ехать"))
    assert rule_facts(view, context, _mutation(view), question) == []
    assert kept_out(view, context, question) == "personal"


@pytest.mark.parametrize("text", ["Решили: код входа 482 913", "Решили, пароль: Qwerty-98765", "482913 — решили, это code",
                                  "Решили, код: AB12CD",
                                  "Решили: коди входу 4821 9912", "Решили, codes: 4821", "Решили, пароль від wifi qwerty12"])
def test_a_decision_with_a_sign_in_code_gives_no_fact(text):
    view = _view(text, ("decision", "Разрешён вход"))
    assert rule_facts(view, WORK, _mutation(view)) == [] and kept_out(view, WORK) == "code"


def test_an_answer_to_a_question_with_a_code_gives_no_fact():
    view = _view("Да")
    assert rule_facts(view, WORK, _mutation(view), _asked("Код 482913 подошёл?")) == []
    assert rule_facts(view, WORK, _mutation(view), _asked("Стол на 14 человек?"))
    split = _view("Решили, 482913", ("decision", "Принят 482913"))
    assert rule_facts(split, WORK, _mutation(split), _asked("Какие коды?")) == []


@pytest.mark.asyncio
async def test_the_model_is_not_asked_about_a_code_or_personal():
    async def ask(*_):
        raise AssertionError("asked")

    for view, context in ((_view("Решили, код 482913"), WORK), (_view(), HOME)):
        assert await model_facts(view, context, _mutation(view), "k", ask) == []


def test_the_model_answer_is_kept_only_with_a_real_quote_and_a_known_kind():
    view = _view()
    kept = parse_facts(_answer({}, {"value": "Второе"}, {"quote": "этого в тексте нет"}, {"quote": ""},
                               {"kind": "plan"}, {"attribute": "цвет"}, {"value": " "}), view, WORK, _mutation(view))
    assert [(f.attribute, f.value) for f in kept] == [("решение", "Кофе у другого поставщика"),
                                                      ("решение 2", "Второе")]


@pytest.mark.parametrize("answer", ["", "не знаю", "[]", '{"facts": 1}', "{}"])
def test_a_broken_answer_is_an_error_not_an_empty_result(answer):
    view = _view()
    with pytest.raises(BadAnswer):
        parse_facts(answer, view, WORK, _mutation(view))


@pytest.mark.asyncio
async def test_the_model_is_not_asked_without_a_topic():
    async def ask(*_):
        raise AssertionError("asked")

    view = _view()
    assert await model_facts(view, EventContext(), _mutation(view), "k", ask) == []


@pytest.mark.parametrize(("attribute", "value"), [
    ("план", "Планируем встречу"), ("предпочтение", "Предпочитаю чай"),
    ("контакт", "Контакт — менеджер"), ("место", "Встреча в офисе"),
])
def test_model_keeps_explicit_new_attribute(attribute, value):
    view = _view(value)
    answer = _answer({"kind": "statement", "attribute": attribute, "value": value, "quote": value})
    assert [(f.attribute, f.value) for f in parse_facts(answer, view, WORK, _mutation(view))] == [(attribute, value)]


def test_model_fact_limit_is_twelve():
    view = _view(" ".join(f"Пункт {n}" for n in range(1, 14)))
    answer = _answer(*({"attribute": "план", "value": f"Пункт {n}", "quote": f"Пункт {n}"}
                       for n in range(1, 14)))
    facts = parse_facts(answer, view, WORK, _mutation(view))
    assert MAX_FACTS == len(facts) == 12
    assert [f.value for f in facts] == [f"Пункт {n}" for n in range(1, 13)]


@pytest.mark.asyncio
async def test_broker_schema_and_token_budget_match_new_fact_limit(monkeypatch):
    async def ask(messages, **kwargs):
        schema = kwargs["response_format"]["json_schema"]["schema"]
        assert schema["properties"]["facts"]["maxItems"] == 12
        assert kwargs["max_tokens"] == 1800
        assert "не более 12" in messages[0]["content"].lower()
        return '{"facts":[]}', {}

    monkeypatch.setattr(facts_module, "chat_async", ask)
    assert await facts_module.ask_broker("Синтетика", 1, "test") == '{"facts":[]}'


def test_the_number_of_a_fact_must_be_in_its_quote():
    view = _view("Оплатили 1 200 000 VND за кофе")
    answers = _answer({"attribute": "сумма", "value": "1200000 за кофе", "quote": "1 200 000 VND"},
                      {"attribute": "сумма", "value": "5000", "quote": "за кофе"})
    assert [f.value for f in parse_facts(answers, view, WORK, _mutation(view))] == ["1200000 за кофе"]


def test_the_cycle_mark_is_not_a_new_rule():
    """Проход по истории и цикл правил разбирают одну ревизию: факт один, второй версии нет."""
    mutation = Mutation(SourceRef("vera_chat", "dima", "1", "r"), Change.NEW, 1)
    fact = Fact("person:1", "решение", "едем", "author", mutation.ref, rule=RULE, seq=1)
    for before, after in ((RULE, UNMARKED_RULE), (UNMARKED_RULE, RULE)):
        assert next_versions([replace(fact, rule=before)], replace(fact, rule=after), mutation) == []
    assert len(next_versions([replace(fact, rule="rules-1")], replace(fact, rule=UNMARKED_RULE), mutation)) == 2
