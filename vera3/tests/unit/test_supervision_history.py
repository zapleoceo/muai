"""The supervision reads only the last events, and its decisions stay the same."""
from __future__ import annotations

import itertools
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta

import pytest
from dashboard import pm_supervision as pm
from dashboard import watchdog_blocked as wd
from sqlalchemy import event as sa_event
from supervision_kit import (
    NOW,
    OLD_SHA,
    SHA,
    ago,
    ask_owner,
    card,
    decisions,
    event,
    followup,
    passes,
    random_cards,
    read_whole_history,
    store,
)
from vera_shared.db import engine as engine_mod
from vera_shared.room.attention import Attention
from vera_shared.room.qa import WORKER

pytestmark = pytest.mark.asyncio
LATER = (0, 20, 61, 200, 420)
#: the first pass at commit 14b99282, before the change; the review engine is off and on
FIRST = {False: [["block", "again"], ["old", "question", "qa", "review"]],
         True: [["block", "again"], ["old", "question", "review", "queue"]]}


def _cards() -> list:
    """One card per case: waiting, question, block, pause, review and an old history."""
    ahead = NOW + timedelta(hours=5)
    old = [event("old", "progress", 8000 - n) for n in range(300)]
    return [
        card("wait", status="blocked", waiting_until=ahead), event("wait", "waiting", 90),
        card("waited", status="blocked", waiting_until=ago(5)), event("waited", "blocked", 300),
        event("waited", "waiting", 200), followup("waited", 100),
        card("question", status="blocked"), event("question", "blocked", 400), event("question", "question", 300),
        card("block", status="blocked"), event("block", "claimed", 50), event("block", "blocked", 1.5),
        card("again", status="blocked"), event("again", "blocked", 500), followup("again", 400),
        event("again", "claimed", 300), event("again", "blocked", 200),
        event("again", "released", 100, {"status": "blocked"}),
        card("known", status="blocked", next_checkpoint_at=ago(-30)), event("known", "blocked", 500), followup("known", 60),
        card("paused", status="blocked"), event("paused", "blocked", 500),
        event("paused", "paused", 400, {"by": "owner", "actor": "owner"}),
        card("review"), event("review", "progress", 90), event("review", "review", 80),
        card("resumed"), event("resumed", "review", 80), event("resumed", "resumed", 70),
        card("qa", lease_until=ago(1)), event("qa", "qa_submitted", 200, {"sha": SHA}),
        event("qa", "ci_failed", 190, {"sha": SHA}, WORKER), event("qa", "ci_failed", 180, {"sha": OLD_SHA}, WORKER),
        card("queue", status="open", auto_pickup=True, next_checkpoint_at=ahead), event("queue", "released", 500),
        followup("queue", 30, state="unassigned", delivery=True),
        card("old", next_checkpoint_at=ago(700), last_progress_at=ago(7700)), event("old", "claimed", 8900),
        event("old", "review", 8800), *old]


async def _both(monkeypatch, rows, prepare=None) -> dict:
    found = []
    for whole in (False, True):
        with monkeypatch.context() as patch:
            if whole:
                read_whole_history(patch)
            await store(rows())
            if prepare:
                await prepare()
            found.append({"taken": await passes(*LATER), **await decisions()})
    assert found[0] == found[1]
    return found[0]


@pytest.mark.parametrize("engine", [False, True])
async def test_decisions_do_not_change(sqlite_db, monkeypatch, engine) -> None:
    monkeypatch.setattr(pm.pm_review_wait, "engine_on", lambda: engine)
    made = await _both(monkeypatch, _cards, lambda: ask_owner("question", 300))
    assert made["taken"][:2] == FIRST[engine]
    warned = {key for key, *_ in made["events"]}
    assert {"wait", "waited", "question", "block", "again", "known", "review", "old"} <= warned
    assert "paused" not in warned


@pytest.mark.parametrize("seed", range(4))
async def test_random_histories_give_the_same_decisions(sqlite_db, monkeypatch, seed) -> None:
    monkeypatch.setattr(pm.pm_review_wait, "engine_on", lambda: seed % 2 == 0)
    made = await _both(monkeypatch, lambda: random_cards(40, 25, seed))
    assert made["messages"]


SHORT = [
    *((kind, None) for kind in (
        "claimed", "resumed", "unblocked", "handoff_accept", "progress", "blocked", "answered", "review", "waiting",
        "question", "ack_answer", "handoff_offer", "rebind", "lease_expired", "heartbeat", "qa_running", "qa_passed",
        "qa_rejected", "qa_deployed")),
    ("released", {"status": "open"}), ("released", {"status": "blocked"}),
    ("qa_submitted", {"sha": SHA, "run": 1}), ("qa_submitted", {"sha": OLD_SHA, "run": 2}),
    ("qa_fallback", {"manual": True, "sha": SHA}), ("qa_fallback", {"manual": False, "sha": SHA}),
    ("ci_failed", {"sha": SHA}), ("ci_failed", {"sha": OLD_SHA}),
    *(("watchdog_action", {"action": action, "checked_at": ago(1).isoformat()}) for action in (
        "pm_followup", "blocked_dispatch", "checkpoint", "escalate", "owner_question_review", "note"))]
EPISODE = [one for one in SHORT if one[0] in ("claimed", "resumed", "unblocked", "blocked", "released", "heartbeat")
           or (one[1] or {}).get("action") in ("pm_followup", "blocked_dispatch", "note")]


async def _histories(symbols, length) -> list:
    """A card for every order of `length` events."""
    rows = []
    for number, history in enumerate(itertools.product(symbols, repeat=length)):
        key = f"h{number}"
        rows += [card(key, status="blocked"), *(
            event(key, kind, 100 - 10 * step, data, WORKER if kind == "ci_failed" else "claude")
            for step, (kind, data) in enumerate(history))]
    await store(rows)
    return [row for row in rows if hasattr(row, "status")]


async def _read(monkeypatch, read) -> tuple:
    async with engine_mod.get_session() as db:
        short = await read(db)
        with monkeypatch.context() as patch:
            read_whole_history(patch)
            return short, await read(db)


@pytest.mark.parametrize("engine", [False, True])
async def test_every_pair_of_events_gives_the_same_signals(sqlite_db, monkeypatch, engine) -> None:
    monkeypatch.setattr(pm.pm_review_wait, "engine_on", lambda: engine)
    keys = [row.task_id for row in await _histories(SHORT, 2)]
    short, whole = await _read(monkeypatch, lambda db: pm._signals(db, "main", keys))
    assert short == whole and len(whole) > 900


async def test_a_red_check_of_another_commit_does_not_hide_the_submitted_one(sqlite_db, monkeypatch) -> None:
    monkeypatch.setattr(pm.pm_review_wait, "engine_on", lambda: True)
    await store([card("t"), event("t", "qa_submitted", 90, {"sha": SHA}), event("t", "ci_failed", 80, {"sha": SHA}, WORKER),
                 event("t", "ci_failed", 70, {"sha": OLD_SHA}, WORKER)])
    async with engine_mod.get_session() as db:
        assert (await pm._signals(db, "main", ["t"]))["t"][pm.pm_review_wait.RED_CI]


async def test_every_three_events_give_the_same_episode(sqlite_db, monkeypatch) -> None:
    """Which block or restart opened the episode, not only whether there is one."""
    rows = await _histories(EPISODE, 3)
    short, whole = await _read(monkeypatch, lambda db: wd._episodes(db, rows))
    assert short == whole and len({at for _, at in whole.values()}) == 4


async def test_the_first_block_after_the_last_restart_opens_the_episode(sqlite_db) -> None:
    rows = [card("t", status="blocked"), event("t", "claimed", 95), event("t", "blocked", 90), event("t", "resumed", 80),
            event("t", "blocked", 70), event("t", "blocked", 60), event("t", "released", 50, {"status": "blocked"})]
    await store(rows)
    async with engine_mod.get_session() as db:
        assert await wd._episodes(db, rows[:1]) == {"t": (4, ago(70))}
        assert [row.id for row in await db.execute(wd._history("main", ["t"]))] == [3, 4, 5, 6]  # nothing older is read


async def test_skipped_cards_are_never_due() -> None:
    """Whatever the history says, `_due` agrees that the card may be left alone."""
    past, ahead = ago(30), NOW + timedelta(minutes=30)
    priors = [{}, {"at": ago(200), "notified": True}, {"stage": "qa_submitted", "stage_at": ago(900), "at": ago(900)},
              {"action": "pm_followup", "at": ago(300), "due": past.isoformat(), "state": "unassigned", "delivery": True},
              {"stage": "review", "stage_at": ago(900), "at": ago(900), "action": "pm_followup"},
              {"change": ("answered", ago(50))}, {"checked": ago(900), "change": ("waiting", ago(950))}]
    skipped = Counter()
    for state, since, wait, check, decision, auto, lease, prior in itertools.product(
            ("in_progress", "blocked", "paused", "unassigned", "answered", "needs_owner", "waiting", "lease_expired",
             "stale_progress", "handoff_pending"), (None, past, NOW), (None, past, ahead), (None, past, ahead),
            (None, "owner", "dot"), (False, True), (None, past, ahead), priors):
        row = card("t", status="blocked", waiting_until=wait, next_checkpoint_at=check, auto_pickup=auto,
                   waiting_decision_owner=decision, lease_until=lease, lease_holder="claude", priority=2)
        label = Attention(state, "", since, None, None)
        early = pm._too_early(row, label, NOW)
        skipped[state] += early
        assert not early or pm._due(row, label, prior, NOW) is None, (state, since, wait, check, prior)
    assert all(skipped[state] for state in ("in_progress", "blocked", "paused", "unassigned", "answered", "waiting"))


@contextmanager
def _reads():
    seen: list[str] = []

    def note(_conn, _cursor, statement, *_):
        seen.append(statement)

    target = engine_mod._engine.sync_engine
    sa_event.listen(target, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        sa_event.remove(target, "before_cursor_execute", note)


async def test_a_quiet_pass_asks_the_same_few_questions_for_any_number_of_cards(sqlite_db, monkeypatch) -> None:
    rules, history = Counter(), Counter()
    for module in (pm, wd):
        monkeypatch.setattr(module, "load_rules", lambda load=module.load_rules, name=module.__name__: (
            rules.update([name]), load())[1])
        monkeypatch.setattr(module, "_history", lambda *args, own=module._history, name=module.__name__: (
            history.update([name]), own(*args))[1])
    asked = []
    for count in (5, 60):
        # Nothing is due: these cards wait or have a later check. A live lease keeps them out of pm_self_pickup.
        await store([row for n in range(count) for row in (
            card(f"w{n}", status="blocked", waiting_until=NOW + timedelta(hours=9), lease_holder="claude",
                 lease_until=NOW + timedelta(hours=9)), event(f"w{n}", "blocked", 90),
            card(f"c{n}", next_checkpoint_at=NOW + timedelta(hours=9)), event(f"c{n}", "progress", 5))])
        rules.clear()
        with _reads() as seen:
            assert await passes(0) == [[], []]
        assert rules == {pm.__name__: 1, wd.__name__: 1}
        assert not history  # a quiet pass never builds a query for the journal of a card
        asked.append(len(seen))
    assert asked[0] == asked[1] <= 12


async def test_rules_are_read_once_when_many_cards_are_due(sqlite_db, monkeypatch) -> None:
    calls = Counter()
    for module in (pm, wd):
        monkeypatch.setattr(module, "load_rules", lambda load=module.load_rules, name=module.__name__: (
            calls.update([name]), load())[1])
    await store([row for n in range(6) for row in (card(f"b{n}", status="blocked"), event(f"b{n}", "blocked", 1.5))])
    taken = await passes(0, 30)
    assert len(taken[0]) == 6 and not taken[3]  # the reason is on the card already
    assert calls == {pm.__name__: 2, wd.__name__: 2}
