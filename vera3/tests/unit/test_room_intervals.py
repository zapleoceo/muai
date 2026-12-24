"""Интервалы выполнения из журнала."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from vera_shared.room.intervals import SEGMENT_KINDS, build_segments
from vera_shared.room.run_spans import pause_spans

T0 = datetime(2026, 10, 9, 8, 0)
NOW = datetime(2026, 10, 9, 12, 0)


def ev(minutes, kind, agent="claude", session="s1", data=None):
    return SimpleNamespace(at=T0 + timedelta(minutes=minutes), kind=kind, agent=agent,
                           session=session, data=data)


def spans(segs):
    return [(s.kind, int((s.start - T0).total_seconds() // 60),
             int((s.end - T0).total_seconds() // 60)) for s in segs]


def test_claim_progress_release():
    segs = build_segments([ev(0, "claimed"), ev(10, "progress"), ev(30, "released")], now=NOW)
    assert spans(segs) == [("held", 0, 30)]


def test_rebind_opens_the_lane_of_the_new_session():
    segs = build_segments([ev(0, "claimed"), ev(10, "rebind", session="s2"),
                           ev(30, "released", session="s2")], now=NOW)
    assert ("held", 10, 30) in spans([s for s in segs if s.session == "s2"])


def test_metadata_edit_does_not_open_a_lane():
    events = [ev(0, "claimed"), ev(10, "released"), ev(20, "metadata_updated")]
    assert spans(build_segments(events, now=NOW)) == [("held", 0, 10)]


def test_pause_resume():
    segs = build_segments([ev(0, "claimed"), ev(10, "paused"), ev(20, "progress"),
                           ev(30, "resumed"), ev(40, "done")], now=NOW)
    assert spans(segs) == [("held", 0, 10), ("paused", 10, 30), ("held", 30, 40)]


def test_question_until_ack():
    segs = build_segments([ev(0, "claimed"), ev(10, "question"), ev(15, "answered", agent=None),
                           ev(25, "ack_answer"), ev(25, "unblocked"), ev(30, "released")], now=NOW)
    assert spans(segs) == [("held", 0, 10), ("blocked", 10, 25), ("held", 25, 30)]


def test_lease_expired_without_release():
    segs = build_segments([ev(0, "claimed"), ev(5, "heartbeat"),
                           ev(60, "lease_expired", agent=None)], now=NOW)
    assert spans(segs) == [("held", 0, 5), ("unknown", 5, 60)]


def test_open_live_lease_ends_at_now():
    segs = build_segments([ev(0, "claimed")], now=NOW, lease_until=NOW + timedelta(hours=1))
    assert segs[0].end == NOW


def test_open_dead_lease_ends_at_lease_until():
    events = [ev(0, "claimed"), ev(10, "heartbeat")]
    segs = build_segments(events, now=NOW, lease_until=T0 + timedelta(minutes=40))
    assert spans(segs) == [("held", 0, 10), ("unknown", 10, 40)]
    assert spans(build_segments(events, now=NOW)) == [("held", 0, 10)]


def test_no_events_no_bars():
    assert build_segments([], now=NOW, lease_until=NOW + timedelta(hours=1)) == []


def test_waiting_cap_then_unknown_gap():
    segs = build_segments([ev(0, "claimed"), ev(5, "waiting", data={"until_seconds": 600}),
                           ev(60, "progress"), ev(70, "released")], now=NOW)
    assert spans(segs) == [("held", 0, 5), ("waiting", 5, 15), ("unknown", 15, 60),
                           ("held", 60, 70)]


def test_new_claim_closes_other_lane():
    segs = build_segments([ev(0, "claimed"), ev(20, "claimed", agent="codex", session="s2"),
                           ev(30, "released", agent="codex", session="s2")], now=NOW)
    assert [(s.agent, s.start, s.end) for s in segs] == [
        ("claude", T0, T0 + timedelta(minutes=20)),
        ("codex", T0 + timedelta(minutes=20), T0 + timedelta(minutes=30))]


def test_update_blocked_sequence_draws_block_not_holding():
    segs = build_segments([ev(0, "claimed"), ev(10, "blocked"), ev(10, "progress"),
                           ev(20, "unblocked"), ev(20, "progress"), ev(30, "released")], now=NOW)
    assert spans(segs) == [("held", 0, 10), ("blocked", 10, 20), ("held", 20, 30)]


def given(minutes, kind="claimed", fence=1, batch="b1", session="s1"):
    return SimpleNamespace(**vars(ev(minutes, kind, session=session)), batch=batch, confirmed=False, fencing_token=fence)


def mark(minutes, kind="progress", fence=1, session="s1"):
    return SimpleNamespace(**vars(ev(minutes, kind, session=session)), batch=None, confirmed=True, fencing_token=fence)


LIVE = {"now": NOW, "lease_until": NOW + timedelta(hours=1)}


def test_a_card_of_a_batch_is_in_reserve_until_the_mark():
    assert spans(build_segments([given(0)], **LIVE)) == [("reserved", 0, 240)]
    for kind in ("progress", "metadata_updated"):
        assert spans(build_segments([given(0), ev(5, "heartbeat"), mark(20, kind), mark(50)], **LIVE)) == [
            ("reserved", 0, 20), ("held", 20, 240)]
    # a mark under another lease, and the same report about a card taken alone: in hand, no proof of work
    assert spans(build_segments([given(0), mark(20, "metadata_updated", fence=9)], **LIVE)) == [("reserved", 0, 240)]
    assert spans(build_segments([given(0, batch=None), mark(20)], **LIVE)) == [("held", 0, 240)]


def test_a_pause_of_a_reserved_card_ends_in_reserve_and_of_a_started_one_in_work():
    pause = [ev(10, "paused"), ev(30, "resumed")]
    assert spans(build_segments([given(0), *pause], **LIVE)) == [("reserved", 0, 10), ("paused", 10, 30), ("reserved", 30, 240)]
    assert spans(build_segments([given(0), mark(5), *pause], **LIVE)) == [
        ("reserved", 0, 5), ("held", 5, 10), ("paused", 10, 30), ("held", 30, 240)]
    owner = [ev(10, "paused", agent="owner", session=""), ev(30, "resumed", agent="owner", session="")]
    assert [s.agent for s in build_segments([given(0), mark(5), *owner], **LIVE) if s.kind in ("held", "held")] == ["claude"]


def test_a_return_ends_the_bar_and_a_later_lease_is_judged_on_its_own():
    events = [given(0), mark(10), ev(20, "released"), given(60, fence=2, batch="b2", session="s2")]
    assert spans(build_segments(events, **LIVE)) == [("reserved", 0, 10), ("held", 10, 20), ("reserved", 60, 240)]
    events[-1] = given(60, fence=2, batch=None, session="s2")
    assert spans(build_segments(events, **LIVE))[-1] == ("held", 60, 240)


def test_a_reconnect_moves_the_card_to_the_new_session():
    again = given(30, "rebind", fence=2, session="s2")
    assert spans(build_segments([given(0), again], **LIVE)) == [("reserved", 0, 30), ("reserved", 30, 240)]
    assert spans(build_segments([given(0), mark(10), again], **LIVE)) == [
        ("reserved", 0, 10), ("held", 10, 30), ("held", 30, 240)]
    assert spans(build_segments([given(0), mark(10), ev(20, "paused"), again], **LIVE)) == [
        ("reserved", 0, 10), ("held", 10, 20), ("paused", 20, 30), ("paused", 30, 240)]


def test_an_unknown_end_of_work_is_not_drawn_as_work():
    started = [given(0), mark(10), mark(40)]
    silent = [("reserved", 0, 10), ("held", 10, 40), ("unknown", 40, 60)]
    assert spans(build_segments(started, now=NOW, lease_until=T0 + timedelta(minutes=60))) == silent
    lost = ev(60, "lease_expired", agent=None, session=None)
    assert spans(build_segments([*started, lost], now=NOW)) == silent
    assert spans(build_segments([*started, given(60, fence=2, batch="b2", session="s2")], **LIVE))[:3] == silent
    alone = [given(0, batch=None), mark(10), mark(40)]
    assert spans(build_segments(alone, now=NOW, lease_until=T0 + timedelta(minutes=60))) == [("held", 0, 40), ("unknown", 40, 60)]


def run(minutes, state, fence=1, session="s1"):
    """A mark a session leaves about its own run: the start is a proof of work, the end is not."""
    return SimpleNamespace(**vars(ev(minutes, "metadata_updated", session=session)), batch=None,
                           confirmed=state == "start", fencing_token=fence, run=state)


@pytest.mark.parametrize(("batch", "before"), [("b1", "reserved"), (None, "held")])
def test_work_is_only_between_the_marks_of_a_run(batch, before):
    first = [given(0, batch=batch), run(10, "start"), run(20, "stop")]
    end = ev(60, "released")
    segs = build_segments([*first, end], now=NOW)
    assert spans(segs) == [(before, 0, 10), ("work", 10, 20), ("held", 20, 60)]
    assert sum((s.end - s.start for s in segs if s.kind == "work"), timedelta()) == timedelta(minutes=10)
    # the gap between two runs is no work, a report in it proves nothing about its length
    assert spans(build_segments([*first, mark(30), run(40, "start"), run(50, "stop"), end], now=NOW)) == [
        (before, 0, 10), ("work", 10, 20), ("held", 20, 40), ("work", 40, 50), ("held", 50, 60)]
    # a stop repeated or without a start changes nothing
    assert spans(build_segments([*first, run(30, "stop"), end], now=NOW)) == spans(segs)


@pytest.mark.parametrize("batch", ["b1", None])
def test_a_run_without_an_end_is_unknown(batch):
    first = [given(0, batch=batch), run(10, "start")]
    segs = build_segments(first, **LIVE)
    assert spans(segs)[1:] == [("running", 10, 240)] and segs[-1].unfinished and segs[-1].holding
    # the lease is over and nobody told the end
    assert spans(build_segments(first, now=NOW, lease_until=T0 + timedelta(minutes=60)))[1:] == [("unknown", 10, 60)]
    assert spans(build_segments([*first, ev(60, "released")], now=NOW))[1:] == [("unknown", 10, 60)]
    # the next lease does not close it, whoever has it
    for session in ("s1", "s2"):
        again = given(60, fence=2, batch="b2", session=session)
        found = spans(build_segments([*first, again, run(70, "start", 2, session), run(80, "stop", 2, session)], **LIVE))
        assert found[1:] == [("unknown", 10, 60), ("reserved", 60, 70), ("work", 70, 80), ("held", 80, 240)]
    # a second start: the first run never told its end
    assert spans(build_segments([*first, run(30, "start"), run(40, "stop")], **LIVE))[1:] == [
        ("unknown", 10, 30), ("work", 30, 40), ("held", 40, 240)]


@pytest.mark.parametrize("batch", ["b1", None])
def test_a_stop_of_another_lease_ends_nothing(batch):
    late = [given(0, batch=batch), run(10, "start"), given(30, fence=2, batch=batch), run(40, "start", 2), run(50, "stop", 1)]
    assert "work" not in {kind for kind, *_ in spans(build_segments(late, **LIVE))}
    foreign = [given(0, batch=batch), run(10, "start", 9), run(20, "stop", 9)]
    assert spans(build_segments(foreign, **LIVE)) == [("reserved" if batch else "held", 0, 240)]


@pytest.mark.parametrize("batch", ["b1", None])
def test_a_run_goes_on_through_a_reconnect(batch):
    events = [given(0, batch=batch), run(10, "start"), given(20, "rebind", 2, batch, "s2"), run(30, "stop", 2, "s2")]
    assert spans(build_segments(events, **LIVE))[1:] == [("work", 10, 20), ("work", 20, 30), ("held", 30, 240)]


def test_a_confirmed_run_is_work_through_a_pause():
    inside = [given(0), run(10, "start"), ev(20, "paused"), ev(30, "resumed"), run(40, "stop")]
    assert spans(build_segments(inside, **LIVE)) == [
        ("reserved", 0, 10), ("work", 10, 20), ("work", 20, 30), ("work", 30, 40), ("held", 40, 240)]
    assert [s.conflict for s in build_segments(inside, **LIVE)] == [False, False, True, False, False]
    # an open run proves nothing, so the pause stays a pause
    assert spans(build_segments(inside[:-1], **LIVE))[1:] == [("running", 10, 20), ("paused", 20, 30), ("running", 30, 240)]
    after = [given(0), mark(5), ev(10, "review"), run(20, "start"), run(30, "stop")]
    assert spans(build_segments(after, **LIVE))[2:] == [("review", 10, 20), ("work", 20, 30), ("review", 30, 240)]
    # a run opens the lane again after a wait that is over
    waited = [given(0, batch=None), ev(5, "waiting", data={"until_seconds": 600}), run(60, "start"), run(70, "stop")]
    assert spans(build_segments(waited, **LIVE)) == [
        ("held", 0, 5), ("waiting", 5, 15), ("unknown", 15, 60), ("work", 60, 70), ("held", 70, 240)]


@pytest.mark.parametrize("kind", ["recovered", "cancelled", "metadata_updated"])
@pytest.mark.parametrize("begin", [mark, lambda at: run(at, "start")])
def test_the_owner_does_not_stretch_the_work_of_a_silent_card(kind, begin):
    owner = [ev(60, kind, agent="owner", session=""), ev(240, "metadata_updated", agent="owner", session="")]
    for batch in ("b1", None):
        first = [given(0, batch=batch), begin(10)]
        for events in (owner[:1], owner):
            segs = build_segments([*first, *events], now=NOW)
            last = 240 if kind == "metadata_updated" and len(events) == 2 else 60
            assert spans(segs)[1:] == [("unknown", 10, last)] and not segs[-1].holding


def test_without_marks_there_is_no_work_at_all():
    """A claim, two idle hours and a report: nothing here proves work, in old records too."""
    for events in ([ev(0, "claimed"), ev(120, "progress"), ev(130, "done")],
                   [given(0, batch=None), mark(120), ev(125, "paused"), ev(128, "resumed"), ev(130, "released")]):
        segs = build_segments(events, now=NOW)
        assert "work" not in {s.kind for s in segs} and "held" in {s.kind for s in segs}


def other(event):
    return SimpleNamespace(**{**vars(event), "agent": "codex"})


def test_a_run_does_not_cross_a_handoff():
    first = [given(0, batch=None), run(10, "start")]
    taken = other(given(30, "handoff_accept", 2, None, "s2"))
    after = [other(run(40, "stop", 2, "s2")), other(ev(60, "released", session="s2"))]
    segs = build_segments([*first, taken, *after], now=NOW)
    assert spans(segs) == [("held", 0, 10), ("unknown", 10, 30), ("held", 30, 60)]
    assert [s.agent for s in segs] == ["claude", "claude", "codex"]


def test_a_run_of_another_agent_is_not_the_work_of_the_holder():
    strange = [other(run(10, "start")), other(run(20, "stop"))]
    assert spans(build_segments([given(0, batch=None), *strange, ev(60, "released")], now=NOW)) == [("held", 0, 60)]
    # it does not end a run of the holder either
    mixed = [given(0, batch=None), run(5, "start"), *strange, run(30, "stop"), ev(60, "released")]
    assert spans(build_segments(mixed, now=NOW)) == [("held", 0, 5), ("work", 5, 30), ("held", 30, 60)]


def test_the_pause_of_the_owner_does_not_become_work():
    held = [given(0, batch=None), ev(5, "paused", agent="owner", session=""), run(10, "start"), run(20, "stop"), ev(60, "released")]
    segs = build_segments(held, now=NOW)
    assert [(s.agent, *spans([s])[0]) for s in segs if s.kind == "work"] == [("claude", "work", 10, 20)]
    assert [spans([s])[0] for s in segs if s.agent == "owner"] == [("paused", 5, 10), ("paused", 20, 60)]


def sent(event, state, by=None, number=7, work=()):
    """A line of the journal about a Broker run. The result brings the boundaries by the clock of the Broker."""
    raw = [[f"{(T0 + timedelta(minutes=at)).isoformat()}+00:00" for at in span] for span in work]
    return SimpleNamespace(**{**vars(event), "sent_state": state, "sent_id": number, "sent_by": by, "work": raw or None})


def broker(minutes, *work, fence=1):
    return sent(mark(minutes, fence=fence), "settled", "claude", work=work)


def test_a_broker_run_is_work_between_its_boundaries():
    alone = given(0, batch=None)
    result = broker(60, (10, 20), (40, 50))
    expected = [("held", 0, 10), ("work", 10, 20), ("held", 20, 40), ("work", 40, 50), ("held", 50, 70)]
    # a result told twice is one run, and an old record without the submitter belongs to the one who sent it
    old = [sent(mark(2), "started"), sent(mark(60), "settled", work=[(10, 20), (40, 50)])]
    for told in ([mark(2), result], [result, broker(61, (10, 30))], old):
        assert spans(build_segments([alone, *told, ev(70, "done")], now=NOW)) == expected
    nobody = sent(mark(60), "settled", work=[(10, 20)])
    for bad in (broker(60, (20, 10)), broker(60, (10, 20), fence=7), broker(60), nobody):
        assert spans(build_segments([alone, bad, ev(70, "done")], now=NOW)) == [("held", 0, 70)]


def work_of(segs, kind="work"):
    return [(s.agent, *spans([s])[0][1:]) for s in segs if s.kind == kind]


def via(event, taker):
    return SimpleNamespace(**{**vars(event), "taker": taker})


@pytest.mark.parametrize("left", [[], [ev(40, "released")], [ev(40, "lease_expired", agent=None)]])
@pytest.mark.parametrize("told", [True, False])
def test_a_run_settled_by_a_later_holder_is_the_work_of_its_submitter(left, told):
    """alpha sends the run, beta takes the card at 40 and writes down the result: beta did nothing."""
    first = [given(0, batch=None), *([sent(mark(1), "started", "claude")] if told else [])]
    taken = [*left, other(given(40, fence=2, batch=None, session="s2"))]
    late = other(sent(mark(60, fence=2, session="s2"), "settled", "claude", work=[(2, 60)]))
    segs = build_segments([*first, *taken, late, other(ev(60, "released", session="s2"))], now=NOW)
    assert work_of(segs) == [("claude", 2, 40)] and work_of(segs, "held")[-1] == ("codex", 40, 60)


def test_a_run_counts_only_for_the_holding_in_which_it_began():
    first = [via(given(0, batch=None), "li-1"), sent(mark(1), "started", "claude")]
    late = sent(mark(60, fence=2), "settled", "claude", work=[(2, 60)])
    end = ev(60, "released")
    again = [ev(30, "released"), via(given(50, fence=2, batch=None), "li-1")]
    segs = build_segments([*first, *again, late, end], now=NOW)
    assert spans(segs) == [("held", 0, 2), ("work", 2, 30), ("held", 50, 60)]
    # sent in the first holding, begun by the clock of the Broker in the second: the first is over, so nothing is painted
    queued = sent(mark(60, fence=2), "settled", "claude", work=[(52, 60)])
    assert work_of(build_segments([*first, *again, queued, end], now=NOW)) == []
    # the clock of the Broker is behind: a run sent in the second holding is no work of the first
    behind = [sent(mark(51, fence=2), "started", "claude"), sent(mark(60, fence=2), "settled", "claude", work=[(25, 60)])]
    assert work_of(build_segments([first[0], *again, *behind, end], now=NOW)) == [("claude", 50, 60)]
    # another registration of the same agent is another holding, a reconnect of the same one is not
    for taker, until in (("li-2", 30), ("li-1", 60)):
        moved = via(given(30, "rebind", 2, None), taker)
        found = work_of(build_segments([*first, moved, late, end], now=NOW))
        assert (found[0][1], found[-1][2]) == (2, until), taker


@pytest.mark.parametrize(("lease", "around"), [(NOW + timedelta(hours=1), "running"), (T0 + timedelta(minutes=90), "unknown")])
def test_an_open_run_does_not_hide_a_finished_one(lease, around):
    events = [given(0, batch=None), run(10, "start"), broker(60, (20, 50))]
    assert spans(build_segments(events, now=NOW, lease_until=lease))[1:4] == [
        (around, 10, 20), ("work", 20, 50), (around, 50, 60 if around == "unknown" else 240)]


def test_a_run_left_by_another_registration_does_not_go_on():
    """Only the registration that began a run may stop it."""
    first = [via(given(0, batch=None), "li-1"), run(10, "start")]
    moved = via(given(30, "rebind", 2, None, "s2"), "li-2")
    segs = build_segments([*first, moved], **LIVE)
    assert spans(segs) == [("held", 0, 10), ("unknown", 10, 30), ("held", 30, 240)] and segs[1].unfinished
    same = via(given(30, "rebind", 2, None, "s2"), "li-1")
    assert spans(build_segments([*first, same], **LIVE))[1:] == [("running", 10, 30), ("running", 30, 240)]


def test_a_pause_ends_with_its_author():
    """The return of the card ends the pause of the holder, only the owner ends his own."""
    owner = {"agent": "owner", "session": ""}
    events = [ev(5, "paused"), ev(10, "paused", **owner), ev(20, "released"), ev(30, "resumed"), ev(40, "resumed", **owner)]
    found = [(int((a - T0).seconds / 60), int((b - T0).seconds / 60)) for a, b in pause_spans(events, NOW)]
    assert found == [(5, 20), (10, 40)]
    assert pause_spans(events[1:3], NOW) == [(T0 + timedelta(minutes=10), NOW)]


def test_kinds_are_known():
    assert len(set(SEGMENT_KINDS)) == 9
