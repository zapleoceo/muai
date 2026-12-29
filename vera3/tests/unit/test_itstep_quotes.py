"""Only selected IT STEP signals can open the work quote path."""
from __future__ import annotations

from datetime import datetime

import pytest
from brain_triage.triage_calls import _scope
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.extraction import EventContext
from vera_shared.knowledge.queue import Change, Mutation
from vera_shared.knowledge.work_quotes import has_quotes, quote_facts
from vera_shared.knowledge.work_scope import WORK_MEMORY


def _view(result: dict, body: str) -> EventView:
    return EventView(1, "slack", "work/reader", "1", "done", occurred_at=datetime(2026, 12, 29),
                     text=body, triage=result)


@pytest.mark.parametrize(("scope", "project"), [(set(), "itstep"), ({2}, "itstep"), ({1}, "veranda")])
def test_unselected_quote_cannot_forge_a_receipt(scope: set[int], project: str) -> None:
    body = "В группе 17 человек"
    result = {"project": project, "signals": [{"type": "news", "summary": f"[факт] {body}"}],
              WORK_MEMORY: True, "itstep_quote_signals": {"0": "факт"}}
    _scope(result, scope, 1)
    assert not has_quotes(_view(result, body))


def test_only_whole_lines_from_the_same_event_are_proposed_once() -> None:
    count, deadline = "В группе 17 человек", "Срок подачи заявки 15 января"
    signals = [{"type": "news", "summary": value} for value in
               (f"[факт] {count}", f"[факт] {count}", f"[срок] {deadline}", "[контакт] other@fixture.invalid")]
    result = {"project": "itstep", "signals": signals}
    _scope(result, {1}, 1)
    assert signals[0]["summary"] == count
    event = _view(result, count + "\n" + deadline)
    mutation = Mutation(event.ref, Change.NEW, 1)
    assert not quote_facts(event, EventContext("itstep", personal=True), mutation, None)
    assert not quote_facts(event, EventContext("veranda"), mutation, None)
    found = quote_facts(event, EventContext("itstep"), mutation, None)
    assert [(f.attribute, f.value) for f in found] == [("факт", count), ("срок", deadline)]
    assert all(f.entity_id == "project:itstep" and f.source == event.ref for f in found)


@pytest.mark.parametrize("signal", [None, {"type": "task", "summary": "[факт] заявка"},
                                    {"type": "news", "summary": 17}, {"type": "event", "summary": "Не выбран"}])
def test_malformed_or_unmarked_signal_is_not_saved(signal: dict | None) -> None:
    result = {"project": "itstep", "signals": [signal]}
    _scope(result, {1}, 1)
    assert not has_quotes(_view(result, "Не выбран"))
