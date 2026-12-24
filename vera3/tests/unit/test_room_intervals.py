"""Интервалы выполнения из журнала."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from vera_shared.room.intervals import build_segments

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
    assert spans(segs) == [("work", 0, 30)]


def test_rebind_opens_the_lane_of_the_new_session():
    segs = build_segments([ev(0, "claimed"), ev(10, "rebind", session="s2"),
                           ev(30, "released", session="s2")], now=NOW)
    assert ("work", 10, 30) in spans([s for s in segs if s.session == "s2"])


def test_metadata_edit_does_not_open_work():
    events = [ev(0, "claimed"), ev(10, "released"), ev(20, "metadata_updated")]
    assert spans(build_segments(events, now=NOW)) == [("work", 0, 10)]


def test_pause_resume():
    segs = build_segments([ev(0, "claimed"), ev(10, "paused"), ev(20, "progress"),
                           ev(30, "resumed"), ev(40, "done")], now=NOW)
    assert spans(segs) == [("work", 0, 10), ("paused", 10, 30), ("work", 30, 40)]


def test_question_until_ack():
    segs = build_segments([ev(0, "claimed"), ev(10, "question"), ev(15, "answered", agent=None),
                           ev(25, "ack_answer"), ev(25, "unblocked"), ev(30, "released")], now=NOW)
    assert spans(segs) == [("work", 0, 10), ("blocked", 10, 25), ("work", 25, 30)]


def test_lease_expired_without_release():
    segs = build_segments([ev(0, "claimed"), ev(5, "heartbeat"),
                           ev(60, "lease_expired", agent=None)], now=NOW)
    assert spans(segs) == [("work", 0, 60)]


def test_open_live_lease_ends_at_now():
    segs = build_segments([ev(0, "claimed")], now=NOW, lease_until=NOW + timedelta(hours=1))
    assert segs[0].end == NOW


def test_open_dead_lease_ends_at_lease_until():
    events = [ev(0, "claimed"), ev(10, "heartbeat")]
    segs = build_segments(events, now=NOW, lease_until=T0 + timedelta(minutes=40))
    assert spans(segs) == [("work", 0, 40)]
    assert spans(build_segments(events, now=NOW)) == [("work", 0, 10)]


def test_no_events_no_bars():
    assert build_segments([], now=NOW, lease_until=NOW + timedelta(hours=1)) == []


def test_waiting_cap_then_unknown_gap():
    segs = build_segments([ev(0, "claimed"), ev(5, "waiting", data={"until_seconds": 600}),
                           ev(60, "progress"), ev(70, "released")], now=NOW)
    assert spans(segs) == [("work", 0, 5), ("waiting", 5, 15), ("unknown", 15, 60),
                           ("work", 60, 70)]


def test_new_claim_closes_other_lane():
    segs = build_segments([ev(0, "claimed"), ev(20, "claimed", agent="codex", session="s2"),
                           ev(30, "released", agent="codex", session="s2")], now=NOW)
    assert [(s.agent, s.start, s.end) for s in segs] == [
        ("claude", T0, T0 + timedelta(minutes=20)),
        ("codex", T0 + timedelta(minutes=20), T0 + timedelta(minutes=30))]


def test_update_blocked_sequence_draws_block_not_work():
    segs = build_segments([ev(0, "claimed"), ev(10, "blocked"), ev(10, "progress"),
                           ev(20, "unblocked"), ev(20, "progress"), ev(30, "released")], now=NOW)
    assert spans(segs) == [("work", 0, 10), ("blocked", 10, 20), ("work", 20, 30)]


def given(minutes, kind="claimed", fence=1, batch="b1", session="s1"):
    return SimpleNamespace(**vars(ev(minutes, kind, session=session)), batch=batch, confirmed=False, fencing_token=fence)


def mark(minutes, kind="progress", fence=1, session="s1"):
    return SimpleNamespace(**vars(ev(minutes, kind, session=session)), batch=None, confirmed=True, fencing_token=fence)


LIVE = {"now": NOW, "lease_until": NOW + timedelta(hours=1)}


def test_a_card_of_a_batch_is_in_reserve_until_the_mark():
    assert spans(build_segments([given(0)], **LIVE)) == [("reserved", 0, 240)]
    for kind in ("progress", "metadata_updated"):
        assert spans(build_segments([given(0), ev(5, "heartbeat"), mark(20, kind), mark(50)], **LIVE)) == [
            ("reserved", 0, 20), ("work", 20, 240)]
    # a mark under another lease, and the same events of a card taken alone
    assert spans(build_segments([given(0), mark(20, "metadata_updated", fence=9)], **LIVE)) == [("reserved", 0, 240)]
    assert spans(build_segments([given(0, batch=None), mark(20)], **LIVE)) == [("work", 0, 240)]


def test_a_pause_of_a_reserved_card_ends_in_reserve_and_of_a_started_one_in_work():
    pause = [ev(10, "paused"), ev(30, "resumed")]
    assert spans(build_segments([given(0), *pause], **LIVE)) == [("reserved", 0, 10), ("paused", 10, 30), ("reserved", 30, 240)]
    assert spans(build_segments([given(0), mark(5), *pause], **LIVE)) == [
        ("reserved", 0, 5), ("work", 5, 10), ("paused", 10, 30), ("work", 30, 240)]
    owner = [ev(10, "paused", agent="owner", session=""), ev(30, "resumed", agent="owner", session="")]
    assert [s.agent for s in build_segments([given(0), mark(5), *owner], **LIVE) if s.kind == "work"] == ["claude"]


def test_a_return_ends_the_bar_and_a_later_lease_is_judged_on_its_own():
    events = [given(0), mark(10), ev(20, "released"), given(60, fence=2, batch="b2", session="s2")]
    assert spans(build_segments(events, **LIVE)) == [("reserved", 0, 10), ("work", 10, 20), ("reserved", 60, 240)]
    events[-1] = given(60, fence=2, batch=None, session="s2")
    assert spans(build_segments(events, **LIVE))[-1] == ("work", 60, 240)


def test_a_reconnect_moves_the_card_to_the_new_session():
    again = given(30, "rebind", fence=2, session="s2")
    assert spans(build_segments([given(0), again], **LIVE)) == [("reserved", 0, 30), ("reserved", 30, 240)]
    assert spans(build_segments([given(0), mark(10), again], **LIVE)) == [
        ("reserved", 0, 10), ("work", 10, 30), ("work", 30, 240)]
    assert spans(build_segments([given(0), mark(10), ev(20, "paused"), again], **LIVE)) == [
        ("reserved", 0, 10), ("work", 10, 20), ("paused", 20, 30), ("paused", 30, 240)]


def test_an_unknown_end_of_work_is_not_drawn_as_work():
    started = [given(0), mark(10), mark(40)]
    silent = [("reserved", 0, 10), ("work", 10, 40), ("unknown", 40, 60)]
    assert spans(build_segments(started, now=NOW, lease_until=T0 + timedelta(minutes=60))) == silent
    lost = ev(60, "lease_expired", agent=None, session=None)
    assert spans(build_segments([*started, lost], now=NOW)) == silent
    assert spans(build_segments([*started, given(60, fence=2, batch="b2", session="s2")], **LIVE))[:3] == silent
    alone = [given(0, batch=None), mark(10), mark(40)]
    assert spans(build_segments(alone, now=NOW, lease_until=T0 + timedelta(minutes=60))) == [("work", 0, 60)]
