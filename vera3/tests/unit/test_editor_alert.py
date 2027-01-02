"""The owner hears once about a BEER AI edition that broke, and nothing about a quality skip."""
from __future__ import annotations

import pytest
from dashboard.console.department import editor_alert
from dashboard.console.studio_team import scheduler
from dashboard.console.studio_team import state as st
from editor_kit import CAPTION, EDITION, PLANNED, install
from sqlalchemy import select
from vera_shared.beer_ai import CHANNEL, post_key
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.owner_mail import box

pytestmark = pytest.mark.asyncio
SOON, LATE = "2026-12-26T04:30:00+00:00", "2026-12-26T07:30:00+00:00"
MIDNIGHT, NEXT_DAY = "2026-12-26T17:15:00+00:00", "2026-12-27T05:00:00+00:00"


async def told() -> list[str]:
    async with get_session() as db:
        return [body["plain"] for body in await db.scalars(select(Item.body).where(Item.kind == box.KIND))]


async def run(state: str) -> None:
    await st.put("run", "r", {"plan": editor_alert.PLAN, "trigger": "schedule", "state": state, "at": PLANNED.isoformat(),
                              "scheduled_at": PLANNED.isoformat()})


async def cover(state: str = "ready") -> None:
    await st.put("editor_cover", EDITION, {"edition": EDITION, "state": state, "at": SOON})


async def post(state: str, **values: str) -> None:
    await st.put("editor_post", post_key(EDITION, CHANNEL), {
        "edition": EDITION, "target": CHANNEL, "caption": CAPTION, "state": state, "at": SOON, **values})


@pytest.mark.parametrize(("run_state", "cover_state", "post_state", "values", "now", "trouble"), [
    ("failed", None, None, {}, SOON, editor_alert.NOT_WRITTEN),
    ("done", "ready", None, {}, SOON, editor_alert.NOT_WRITTEN),
    ("done", "failed", "queued", {}, SOON, editor_alert.NO_COVER),
    ("done", "ready", "failed", {"error": "Telegram: revoked"}, SOON, editor_alert.NOT_SENT),
    ("done", "ready", "failed", {"error": "Telegram: expired", "delivery": "approved"}, SOON, editor_alert.NOT_SENT),
    ("done", "ready", "failed", {"error": "Telegram: failed", "delivery": "pending"}, SOON, editor_alert.NOT_SENT),
    ("done", "ready", "failed", {"error": "Telegram: revoked", "delivery": "pending"}, SOON, editor_alert.NOT_SENT),
    ("done", "ready", "queued", {"error": "Хаб не подтвердил операцию"}, MIDNIGHT, editor_alert.NOT_SENT),
    ("done", "ready", "preparing", {}, MIDNIGHT, editor_alert.UNCLEAR),
    ("done", "ready", "unconfirmed", {}, SOON, editor_alert.UNCLEAR),
    ("done", "ready", "queued", {"error": "Хаб не подтвердил операцию"}, LATE, editor_alert.DELAYED),
])
async def test_broken_edition_is_told_once(sqlite_db, monkeypatch, run_state, cover_state, post_state, values, now, trouble):
    install(monkeypatch, now)
    await run(run_state)
    if cover_state:
        await cover(cover_state)
    if post_state:
        await post(post_state, **values)
    for _ in range(3):
        await editor_alert.check()
    [message] = await told()
    assert message.startswith("\n".join(trouble))


@pytest.mark.parametrize(("run_state", "post_state", "values", "now"), [
    ("done", None, {}, LATE),  # no worthy news
    ("running", None, {}, SOON),
    ("cancelled", None, {}, SOON),
    ("done", "sent", {}, LATE),
    ("done", "prepared", {}, SOON),
    ("done", "failed", {"error": "Telegram: cancelled"}, SOON),
    ("done", "failed", {"error": "Telegram: expired", "delivery": "pending"}, SOON),
    ("done", "prepared", {"delivery": "pending"}, MIDNIGHT),  # the buttons are in front of him
    ("failed", None, {}, NEXT_DAY),
])
async def test_silence(sqlite_db, monkeypatch, run_state, post_state, values, now):
    install(monkeypatch, now)
    await run(run_state)
    if post_state:
        await cover()
        await post(post_state, **values)
    await editor_alert.check()
    assert await told() == []


@pytest.mark.parametrize(("run_state", "cover_state", "post_state"), [
    ("failed", None, None), ("done", "ready", None), ("done", "failed", "queued"),
    ("done", "ready", "failed"), ("done", "ready", "unconfirmed"), ("done", "ready", "queued")])
async def test_channel_not_switched_on_is_silent(sqlite_db, monkeypatch, run_state, cover_state, post_state):
    install(monkeypatch, LATE)
    monkeypatch.delenv("BEER_AI_CHANNEL_ID")
    await run(run_state)
    if cover_state:
        await cover(cover_state)
    if post_state:
        await post(post_state)
    await editor_alert.check()
    assert await told() == []


@pytest.mark.parametrize(("early", "message"), [
    (("queued",), editor_alert.DELAYED), (("unconfirmed",), editor_alert.UNCLEAR),
    (("queued", "unconfirmed"), editor_alert.DELAYED)])
async def test_one_early_message_and_one_about_the_failure(sqlite_db, monkeypatch, early, message):
    install(monkeypatch, LATE)
    await run("done")
    await cover()
    for state in (*early, "failed", *early):
        await post(state, error="Telegram: failed")
        for _ in range(2):
            await editor_alert.check()
    titles = sorted(text.split("\n")[0] for text in await told())
    assert titles == sorted([message[0], editor_alert.FAILED])


async def by_hand(state: str) -> None:
    await st.put("run", "hand", {"plan": editor_alert.PLAN, "trigger": "manual", "state": state, "at": LATE})


@pytest.mark.parametrize("hand", [None, "done", "failed"])
async def test_planned_run_that_did_not_start_is_told_once(sqlite_db, monkeypatch, hand):
    if hand:
        await by_hand(hand)
    install(monkeypatch, SOON)
    await editor_alert.check()
    assert await told() == []  # it still may start
    for now in ("2026-12-26T04:31:00+00:00", LATE):
        install(monkeypatch, now)
        await editor_alert.check()
    [message] = await told()
    assert message.startswith("\n".join(editor_alert.NOT_STARTED))


@pytest.mark.parametrize(("planned", "hand", "count"), [("failed", "done", 1), ("done", "failed", 0)])
async def test_run_by_hand_does_not_speak_for_the_planned_one(sqlite_db, monkeypatch, planned, hand, count):
    install(monkeypatch, LATE)
    await run(planned)
    await by_hand(hand)
    await editor_alert.check()
    assert len(await told()) == count


@pytest.mark.parametrize("has_slot", [False, True])
async def test_old_run_without_slot_and_later_slot_do_not_hide_the_edition(sqlite_db, monkeypatch, has_slot):
    install(monkeypatch, LATE)
    if has_slot:
        await run("done")
    await st.put("run", "legacy", {"plan": editor_alert.PLAN, "trigger": "schedule", "state": "done", "at": LATE})
    await st.put("run", "other", {"plan": editor_alert.PLAN, "trigger": "schedule", "state": "done", "at": LATE,
                                  "scheduled_at": LATE})
    await editor_alert.check()
    messages = await told()
    if has_slot:
        assert messages == []
    else:
        [message] = messages
        assert message.startswith("\n".join(editor_alert.NOT_STARTED))


async def test_failure_of_an_earlier_week_is_not_told_today(sqlite_db, monkeypatch):
    install(monkeypatch, "2027-01-02T04:30:00+00:00")
    await run("failed")
    await editor_alert.check()
    assert await told() == []


async def test_studio_loop_runs_the_check(sqlite_db, monkeypatch):
    install(monkeypatch, SOON)
    await run("failed")
    await scheduler.tick(schedule=False)
    assert len(await told()) == 1


async def test_daily_skip_is_silent_and_unknown_outcome_notifies_once(sqlite_db, monkeypatch):
    monkeypatch.setenv("BEER_AI_DAILY_EDITION", "on")
    install(monkeypatch, "2026-12-28T04:35:00+00:00")
    await st.put("run", "daily", {"plan": editor_alert.PLAN, "cadence": "daily", "trigger": "schedule",
                                 "scheduled_at": "2026-12-28T04:00:00+00:00", "state": "done",
                                 "at": "2026-12-28T04:00:00+00:00"})
    await editor_alert.check()
    assert await told() == []
    await st.put("editor_post", post_key("2026-12-28", CHANNEL), {
        "edition": "2026-12-28", "cadence": "daily", "target": CHANNEL, "state": "unconfirmed", "at": st.clock()})
    await editor_alert.check()
    await editor_alert.check()
    [message] = await told()
    assert "дневной пост BEER AI" in message and "второй раз сервер не отправит" in message
