"""A CI letter whose card nobody has yet: asked again when that changes, and never too late or twice."""
from __future__ import annotations

from datetime import timedelta

import pytest
from ci_mail_kit import KEY, RUN, arrive, ci_env
from ci_path_kit import pr_card, settle, world
from dashboard.console.inbox import mark_read as caller
from dashboard.console.inbox import mark_read_later
from gmail_mark_read_kit import audit
from ingestor_gmail import hub_http
from office_mail_fake import run_body
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_office_mail import OfficeMailItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.mail_intake import ci_green
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def env(monkeypatch):
    ci_env(monkeypatch)


async def change(model, key, **values):
    async with get_session() as db:
        row = await db.get(model, key)
        for name, value in values.items():
            setattr(row, name, value)


async def change_card(**values):
    await change(RoomTaskRow, ("main", "active-pr"), **values)


async def results():
    return [row.args["result"] for row in await audit()]


async def unheld(monkeypatch, mode="dry_run"):
    found = await world(monkeypatch, mode)
    await pr_card(responsible=None)
    await arrive()
    await settle()
    return found


@pytest.mark.parametrize("taken", [
    {"responsible": "author"}, {"status": "done"},
    {"lease_holder": "dot", "lease_until": utc_naive_now() + timedelta(days=1)}])
async def test_asked_once_when_the_card_is_taken(sqlite_db, monkeypatch, taken):
    _, _, calls = await unheld(monkeypatch)
    await settle()
    assert not calls and not await results()  # nothing changed: no request, no audit row
    await change_card(**taken)
    for _ in range(3):
        await settle()
    assert await results() == ["would_mark"] and len(calls) == 1


async def test_green_run_is_noticed_within_the_github_limit(sqlite_db, monkeypatch):
    _, github, calls = await unheld(monkeypatch)
    seen = github.calls
    await settle()
    assert github.calls == seen  # the failure has just been checked
    await change(OfficeMailItemRow, KEY, created_at=utc_naive_now() - ci_green.EVERY)
    await settle()
    after = github.calls
    assert after == seen + 2 and not calls
    github.runs[RUN] = run_body(RUN, "success", attempt=2)
    await settle()
    assert github.calls == after and not calls  # EVERY has not passed yet
    past = (utc_naive_now() - ci_green.EVERY).isoformat()
    await change(OfficeMailItemRow, KEY, data={"later": None, "later_at": past})
    await settle()
    assert github.calls == after + 1 and await results() == ["would_mark"]


@pytest.mark.parametrize("trouble", ["limited", "broken"])
async def test_silent_github_changes_nothing(sqlite_db, monkeypatch, trouble):
    _, github, calls = await unheld(monkeypatch)
    await change(OfficeMailItemRow, KEY, created_at=utc_naive_now() - ci_green.EVERY)
    setattr(github, trouble, True if trouble == "limited" else {RUN})
    seen = github.calls
    for _ in range(3):
        await settle()
    assert github.calls == seen + 1 and not calls


async def test_one_run_per_look_and_the_longest_waiting_first(sqlite_db, monkeypatch):
    _, github, _ = await unheld(monkeypatch)
    now = utc_naive_now()
    async with get_session() as db:
        for n, age in ((20, 30), (21, 50)):
            github.runs[n] = run_body(n)
            db.add(OfficeMailItemRow(key=f"ci:zapleoceo/muai:{n}:1", kind="ci", decision="notified",
                                     task_ids=["active-pr"], created_at=now - timedelta(minutes=age)))
    async def stored():
        async with get_session() as db:
            return [await db.get(OfficeMailItemRow, f"ci:zapleoceo/muai:{n}:1") for n in (20, 21)]

    for _ in range(2):  # the limit is one for the whole list
        await ci_green.look_again(await stored(), github.transport())
    first, second = await stored()
    assert first.data is None and second.data["later_at"]


@pytest.mark.parametrize("field", ["occurred_at", "received_at"])
async def test_too_late_stays_unread(sqlite_db, monkeypatch, field):
    _, _, calls = await unheld(monkeypatch)
    await change(EventRow, 1, **{field: utc_naive_now() - mark_read_later.WINDOW})
    await change_card(responsible="author")
    assert not await mark_read_later._unanswered()
    await settle()
    assert not calls


async def test_only_the_newest_letters_are_looked_at(sqlite_db, monkeypatch):
    await unheld(monkeypatch)
    monkeypatch.setattr(mark_read_later, "LIMIT", 1)
    await arrive(2, "def456")
    await settle()
    assert await mark_read_later._unanswered() == {2: KEY}


async def test_request_on_its_way_is_not_doubled(sqlite_db, monkeypatch):
    await unheld(monkeypatch)
    task = caller._start(1)
    caller.ask_again([1])
    assert caller._running == {task}
    await task


@pytest.mark.parametrize("late", [
    {"waiting_decision_owner": "owner"}, {"waiting_decision_owner": "dima"}, {"status": "cancelled"},
    {"responsible": None}, {"personal": True}, {"recovery_hold": True}])
async def test_card_changed_right_before_the_write(sqlite_db, monkeypatch, late):
    """The first permit was given; the card changed while Gmail was returning the letter."""
    google, _, _ = await world(monkeypatch, "on")
    await pr_card()
    await arrive()
    read = hub_http._get

    async def slow_read(*args, **kwargs):
        message = await read(*args, **kwargs)
        await change_card(**late)
        return message

    monkeypatch.setattr(hub_http, "_get", slow_read)
    await settle()
    await settle()
    assert await results() == ["not_admitted"] and not google.writes
    monkeypatch.setattr(hub_http, "_get", read)
    await change_card(waiting_decision_owner=None, status="open", responsible="author",
                      personal=False, recovery_hold=False)
    await settle()
    assert await results() == ["not_admitted", "marked"] and len(google.writes) == 1
