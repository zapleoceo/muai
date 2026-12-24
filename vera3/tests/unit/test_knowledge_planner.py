"""План очереди знаний: что ставится, что ждёт, что снимается; вход отсева из события."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest
from vera_shared.knowledge.events_view import (
    WITHDRAWN_STATUSES,
    EventHead,
    EventView,
    event_key,
    sift_input,
)
from vera_shared.knowledge.planner import Plan, Tracked, plan_batch
from vera_shared.knowledge.queue import Change, Mutation, QueueStatus
from vera_shared.knowledge.sift import Signal
from vera_shared.memory.store import SUPERSEDED_STATUS

NOW = datetime(2026, 12, 24)
VIEW = EventView(7, "telegram", "userbot", "tg:1", "done", occurred_at=NOW,
                 text="Давай встретимся завтра у офиса")


def _plan(*views: EventHead, known: Plan | None = None, rows: list[int] | None = None,
          is_open: bool = True) -> Plan:
    tracked = list(known.tracked.values()) if known else []
    return plan_batch(rows or [v.row_id for v in views], views, tracked, lambda *_: is_open, NOW)


def _changes(plan: Plan) -> list[tuple[str, Change, int]]:
    return [(i.event_key, i.mutation.change, i.mutation.seq) for i in plan.items]


KEY = event_key("telegram", "userbot", "tg:1")


def test_new_repeat_and_edit():
    first = _plan(VIEW)
    assert _changes(first) == [(KEY, Change.NEW, 1)]
    assert first.items[0].status is QueueStatus.PENDING
    repeat = _plan(VIEW, known=first)
    assert not repeat.items and not repeat.tracked and repeat.counts == {"unchanged": 1}
    assert _changes(_plan(replace(VIEW, text="Встреча отменяется, всё в силе"), known=first)) == [
        (KEY, Change.CHANGED, 2)]
    assert _changes(_plan(replace(VIEW, transcript="слова"), known=first)) == [(KEY, Change.CHANGED, 2)]


@pytest.mark.parametrize("status", ["pending", "processing", "media_pending", "error", "unheard_of"])
def test_unfinished_and_unknown_statuses_wait(status):
    plan = _plan(replace(VIEW, status=status))
    assert not plan.items and not plan.tracked and plan.counts == {"deferred": 1}


def test_noise_is_kept_as_a_skipped_row():
    plan = _plan(replace(VIEW, text="Chat: Работа\n---\nок, спасибо!"))
    assert (plan.items[0].status, plan.items[0].reason) == (QueueStatus.SKIPPED, "ack")
    assert plan.counts == {"sifted": 1}


def test_hidden_deleted_and_unknown_to_the_queue():
    first = _plan(VIEW)
    hidden = replace(VIEW, status="hidden", text="")
    assert _changes(_plan(hidden, known=first, is_open=False)) == [(KEY, Change.RETRACTED, 2)]
    gone = _plan(rows=[7], known=first)
    assert _changes(gone) == [(KEY, Change.RETRACTED, 2)]
    assert gone.tracked[KEY].row_id is None and gone.items[0].priority == 0
    assert not _plan(hidden).items and not _plan(rows=[7]).items
    assert not _plan(rows=[7], known=gone).items


def test_a_closed_source_is_counted_and_not_tracked():
    plan = _plan(VIEW, replace(VIEW, row_id=8, event_id="tg:2"), is_open=False)
    assert not plan.items and not plan.tracked
    assert plan.closed == {("telegram", "userbot"): 2}


def test_the_decision_needs_no_text():
    first, head = _plan(VIEW), EventHead(7, "telegram", "userbot", "tg:1", "hidden")
    assert _changes(_plan(head, known=first, is_open=False)) == [(KEY, Change.RETRACTED, 2)]
    ready = replace(head, status="done")
    assert _plan(ready, is_open=False).closed == {("telegram", "userbot"): 1}
    changed_meanwhile = _plan(ready, known=first)
    assert not changed_meanwhile.items and changed_meanwhile.counts == {"deferred": 1}


def test_trello_is_closed_by_board():
    cards = [replace(VIEW, row_id=n, source="trello", account="me", event_id=str(n), board=board)
             for n, board in enumerate(("on", "off", None))]
    plan = plan_batch([0, 1, 2], cards, [], lambda source, scope: (source, scope) == ("trello", "on"), NOW)
    assert [i.mutation.ref.event_id for i in plan.items] == ["0"]
    assert plan.closed == {("trello", "off"): 1, ("trello", ""): 1}


def test_a_new_key_retires_the_old_one():
    moved = replace(VIEW, event_id="tg:-1001")
    plan = _plan(moved, known=_plan(VIEW))
    new = event_key("telegram", "userbot", "tg:-1001")
    assert _changes(plan) == [(KEY, Change.RETRACTED, 2), (new, Change.NEW, 1)]
    assert (plan.tracked[KEY].row_id, plan.tracked[new].row_id) == (None, 7)


def test_another_row_takes_the_key_over():
    first = _plan(VIEW)
    taken = _plan(replace(VIEW, row_id=9), known=first)
    assert not taken.items and taken.tracked[KEY].row_id == 9
    both = plan_batch([9, 7], [replace(VIEW, row_id=9)], list(first.tracked.values()), lambda *_: True, NOW)
    assert not both.items, "удалённая прежняя строка не снимает событие, которым владеет новая"


def test_a_broken_identity_is_counted():
    assert _plan(replace(VIEW, event_id=" ")).counts == {"invalid": 1}


def test_the_key_ignores_spaces_and_an_empty_account():
    assert event_key(" a", "", "1 ") == event_key("a", None, "1") != event_key("a", "b", "1")
    assert SUPERSEDED_STATUS in WITHDRAWN_STATUSES


def _input(view: EventView):
    return sift_input(view, Mutation(view.ref, Change.NEW, 1))


def test_sift_input_reads_the_source_fields():
    mail = replace(VIEW, source="gmail", importance=60, metadata={
        "from": "Shop <no-reply@example.org>", "bulk": ["list-unsubscribe", "list-id"]},
        triage={"signals": [{"type": "decision"}]})
    item = _input(mail)
    assert (item.sender, item.list_unsubscribe, item.importance, item.signal, item.sender_is_bot) == (
        "no-reply@example.org", True, 3, Signal.DECISION, False)
    chat = _input(replace(VIEW, importance=59, metadata={"sender_username": "CI_bot", "chat_title": "Сборки"}))
    assert (chat.sender_is_bot, chat.chat_title, chat.importance, chat.signal) == (True, "Сборки", 2, None)
    assert len(_input(replace(VIEW, text="слово " * 9000)).text) <= 8000


def test_a_view_does_not_print_its_text():
    assert "встретимся" not in repr(VIEW)
    assert isinstance(next(iter(_plan(VIEW).tracked.values())), Tracked)
