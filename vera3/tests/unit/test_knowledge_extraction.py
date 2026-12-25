"""Факты из события: правила решений и разбор ответа модели. Модель поддельная."""
from __future__ import annotations

import json
from datetime import datetime

import pytest
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.extraction import EventContext, rule_facts
from vera_shared.knowledge.facts import FactStatus
from vera_shared.knowledge.model_facts import BadAnswer, model_facts, parse_facts
from vera_shared.knowledge.queue import Change, Mutation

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
    (WORK, "project:veranda"), (HOME, "entity:5"), (EventContext("other", 5), "entity:5"),
    (EventContext("unknown", None), None), (EventContext("family", None), None)])
def test_the_topic_is_a_work_project_or_the_author(context, topic):
    assert context.topic == topic


def test_a_decision_becomes_a_proposed_fact_of_its_event():
    view = _view("Решили сменить поставщика", ("decision", "Новый поставщик"), ("task", "Позвонить"),
                 ("decision", "Старый договор закрыт"))
    facts = rule_facts(view, WORK, _mutation(view))
    assert [(f.entity_id, f.attribute, f.value) for f in facts] == [
        ("project:veranda", "решение", "Новый поставщик"), ("project:veranda", "решение 2", "Старый договор закрыт")]
    assert {(f.source, f.seq, f.status, f.valid_from, f.author) for f in facts} == {
        (view.ref, 3, FactStatus.PROPOSED, DAY, "entity:5")}


def test_no_fact_without_the_signal_the_word_or_a_topic():
    said = _view("Решили сменить поставщика", ("decision", "Новый поставщик"))
    for view, context in ((_view("Решили сменить поставщика"), WORK),
                          (_view("Может, сменим поставщика", ("decision", "Новый поставщик")), WORK),
                          (said, EventContext())):
        assert rule_facts(view, context, _mutation(view)) == []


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


def test_the_number_of_a_fact_must_be_in_its_quote():
    view = _view("Оплатили 1 200 000 VND за кофе")
    answers = _answer({"attribute": "сумма", "value": "1200000 за кофе", "quote": "1 200 000 VND"},
                      {"attribute": "сумма", "value": "5000", "quote": "за кофе"})
    assert [f.value for f in parse_facts(answers, view, WORK, _mutation(view))] == ["1200000 за кофе"]
