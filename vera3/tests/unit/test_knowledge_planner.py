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
                 text="Договорились: встретимся завтра у офиса")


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


NOOP = replace(VIEW, text="Давай встретимся завтра у офиса")


def test_plain_new_event_indexes_source_without_queueing_or_repeat_writes():
    first = _plan(NOOP)
    assert first.counts == {"prefiltered": 1} and not first.items
    state = first.tracked[KEY]
    assert state.row_id == VIEW.row_id and state.state.seq == 1 and state.unqueued_initial
    again = _plan(NOOP, known=first)
    assert again.counts == {"unchanged": 1} and not again.items and not again.tracked
    assert _changes(_plan(replace(NOOP, text="Новое сообщение"), known=first)) == [
        (KEY, Change.CHANGED, 2)]
    assert _changes(_plan(rows=[NOOP.row_id], known=first)) == [(KEY, Change.RETRACTED, 2)]


def test_late_signal_on_same_revision_materializes_exactly_once():
    first = _plan(NOOP)
    late = replace(NOOP, triage={"signals": [{"type": "decision", "summary": "Решили встретиться"}]})
    assert late.ref == NOOP.ref
    second = _plan(late, known=first)
    assert _changes(second) == [(KEY, Change.NEW, 1)]
    assert not second.tracked[KEY].unqueued_initial
    again = _plan(late, known=second)
    assert not again.items and not again.tracked


def test_expired_drop_audit_not_recreated_on_replay():
    dropped = _plan(replace(NOOP, text="ок"))
    expired = Plan(tracked={KEY: replace(dropped.tracked[KEY], unqueued_initial=True)})
    assert not _plan(replace(NOOP, text="ок"), known=expired).items


@pytest.mark.parametrize("view", [
    replace(NOOP, text="Решили выдать ключ"),
    replace(NOOP, text="Оплата 190 USD"),
    replace(NOOP, importance=80),
    replace(NOOP, text="Договорились " + "слово " * 100),
    replace(NOOP, text="да"),
    replace(NOOP, text="голос", transcript="Решили выдать ключ"),
    replace(NOOP, metadata={"reply_to_msg_id": 5}),
    replace(NOOP, metadata={"in_thread": True}),
])
def test_possible_candidates_and_question_context_are_not_prefiltered(view):
    assert len(_plan(view).items) == 1


def test_unmarked_service_text_is_prefiltered_but_audited_drop_is_unchanged():
    bot = replace(NOOP, metadata={"sender_username": "servicebot"})
    assert not _plan(bot).items
    assert not _plan(replace(NOOP, text="привет")).items
    assert _plan(replace(NOOP, text="ок")).items[0].status is QueueStatus.SKIPPED


def test_mixed_synthetic_batch_keeps_all_identity_rows_and_only_candidate_jobs():
    views = [replace(NOOP, row_id=n, event_id=str(n)) for n in range(1000)]
    views += [replace(VIEW, row_id=n, event_id=str(n)) for n in range(1000, 1010)]
    report = _plan(*views)
    assert len(report.tracked) == 1010
    assert len(report.items) == 10
    assert report.counts == {"prefiltered": 1000, "queued": 10}
