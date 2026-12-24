"""A CI letter whose card nobody has yet: asked again when that changes, and never too late or twice."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from ci_mail_kit import HELD, KEY, RUN, arrive, ci_env
from ci_path_kit import change, pr_card, settle, world
from dashboard.console.inbox import mark_read as caller
from dashboard.console.inbox import mark_read_later, repo
from dashboard.console.studio_team import state as st
from dashboard.pm_supervision import reconcile_office
from fastapi import HTTPException
from gmail_mark_read_kit import audit
from ingestor_gmail import hub_http
from office_mail_fake import run_body
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_office_mail import OfficeMailCursorRow, OfficeMailItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.mail_intake import ci_green
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def env(monkeypatch):
    ci_env(monkeypatch)


async def change_card(**values):
    await change(RoomTaskRow, ("main", "active-pr"), **values)


async def results():
    return [row.args["result"] for row in await audit()]


async def unheld(monkeypatch, mode="dry_run"):
    found = await world(monkeypatch, mode)
    await pr_card(held=False)
    await arrive()
    await settle()
    return found


@pytest.mark.parametrize("taken", [
    {"status": "done"}, HELD])
async def test_asked_once_when_the_card_is_taken(sqlite_db, monkeypatch, taken):
    _, _, calls = await unheld(monkeypatch)
    await settle()
    assert not calls and not await results()  # nothing changed: no request, no audit row
    await change_card(**taken)
    for _ in range(3):
        await settle()
    assert await results() == ["would_mark"] and len(calls) == 1


async def test_name_written_by_the_supervision_is_not_a_holder(sqlite_db, monkeypatch):
    _, _, calls = await unheld(monkeypatch)
    assert await reconcile_office(utc_naive_now() + timedelta(minutes=4)) == ["active-pr"]
    async with get_session() as db:
        assert (await db.get(RoomTaskRow, ("main", "active-pr"))).responsible == "PM_Astra_Acer"
    await settle()
    assert not calls


async def aged(key=KEY, minutes=11):
    """The last look at this run and the last look at any run were long enough ago."""
    await change(OfficeMailItemRow, key, created_at=utc_naive_now() - timedelta(minutes=minutes), data=None)
    async with get_session() as db:
        if last := await db.get(OfficeMailCursorRow, ci_green.CONSUMER):
            last.last_event_id -= 660


async def test_green_run_is_noticed(sqlite_db, monkeypatch):
    _, github, calls = await unheld(monkeypatch)
    seen = github.calls
    await settle()
    assert github.calls == seen  # the failure has just been checked
    await aged()
    await settle()
    assert github.calls == seen + 2
    github.runs[RUN] = run_body(RUN, "success", attempt=2)
    await aged()
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "dry")
    await settle()
    assert github.calls == seen + 2  # GitHub is asked only while the intake is on
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "on")
    await settle()
    assert github.calls == seen + 3 and not calls
    await settle()
    assert await results() == ["would_mark"]


async def test_github_budget_holds_when_letters_leave_the_list(sqlite_db, monkeypatch):
    """Eight runs are green: each answered letter must not free the next look."""
    _, github, _ = await unheld(monkeypatch)
    keys = []
    async with get_session() as db:
        for n in range(20, 28):
            keys.append(f"ci:zapleoceo/muai:{n}:1")
            github.runs[n] = run_body(n, "success")
            db.add(OfficeMailItemRow(key=keys[-1], kind="ci", decision="notified", task_ids=["active-pr"],
                                     created_at=utc_naive_now() - timedelta(minutes=n)))

    async def red():
        async with get_session() as db:
            found = [await db.get(OfficeMailItemRow, key) for key in keys]
        return [item for item in found if not ci_green.is_green(item)]

    seen = github.calls
    for _ in range(8):
        await ci_green.look_again(await red(), github.transport())
    assert github.calls == seen + 1
    assert keys[-1] not in {item.key for item in await red()}  # the longest waiting one went first


@pytest.mark.parametrize("trouble", ["limited", "broken", "not json"])
async def test_silent_github_changes_nothing(sqlite_db, monkeypatch, trouble):
    _, github, calls = await unheld(monkeypatch)
    await aged()
    if trouble == "not json":
        def handle(request):
            github.calls += 1
            return httpx.Response(200, text="<html>")
        monkeypatch.setattr(github, "transport", lambda: httpx.MockTransport(handle))
    else:
        setattr(github, trouble, True if trouble == "limited" else {RUN})
    seen = github.calls
    for _ in range(3):
        await settle()
    assert github.calls == seen + 1 and not calls
    async with get_session() as db:
        assert (await db.get(OfficeMailItemRow, KEY)).data["later_at"]  # the next run gets its turn
    await change_card(**HELD)
    await settle()
    assert await results() == ["would_mark"]


@pytest.mark.parametrize("field", ["occurred_at", "received_at"])
async def test_too_late_stays_unread(sqlite_db, monkeypatch, field):
    _, _, calls = await unheld(monkeypatch)
    await change(EventRow, 1, **{field: utc_naive_now() - mark_read_later.WINDOW})
    await change_card(**HELD)
    assert not await mark_read_later._unanswered()
    await settle()
    assert not calls


async def test_newer_untaken_letters_do_not_hide_a_taken_one(sqlite_db, monkeypatch):
    await unheld(monkeypatch)
    monkeypatch.setattr(mark_read_later, "ASKED", 1)
    other = KEY.replace(":19:", ":20:")
    async with get_session() as db:
        db.add(OfficeMailItemRow(key=other, kind="ci", decision="notified", task_ids=["nobody"]))
    for ident in range(2, 6):
        await arrive(ident, f"def45{ident}")
        await st.put(repo.RECEIPT, str(ident), {"decision": "action", "ci_key": other, "task_id": "nobody"})
    await change_card(**HELD)
    await settle()
    row, = await audit()
    assert (row.args["event_id"], row.args["result"]) == (1, "would_mark")


async def test_request_that_ends_during_the_read_is_not_doubled(sqlite_db, monkeypatch):
    _, _, calls = await unheld(monkeypatch)
    await change_card(**HELD)
    read = mark_read_later._unanswered

    async def slow_read():
        found = await read()
        for task in list(caller._running):
            await task
        return found

    monkeypatch.setattr(mark_read_later, "_unanswered", slow_read)
    caller._start(1)
    await mark_read_later.ask_later()
    assert len(calls) == 1 and not caller._running and await results() == ["would_mark"]


async def test_two_dashboards_leave_one_audit_row(sqlite_db, monkeypatch):
    await unheld(monkeypatch)
    await change_card(**HELD)
    scalar = AsyncSession.scalar

    async def slow_scalar(*args, **kwargs):
        found = await scalar(*args, **kwargs)
        await asyncio.sleep(0.02)
        return found

    monkeypatch.setattr(AsyncSession, "scalar", slow_scalar)
    await asyncio.gather(caller._mark(1), caller._mark(1))
    row, = await audit()
    assert (row.args["result"], row.args["tries"], row.target_id) == ("would_mark", 2, 1)


@pytest.mark.parametrize("answer,asked", [
    ("google_unavailable", 3), ("permit_unavailable", 3), ("google_http_503", 3), ("google_http_429", 3), ("google_http_403", 1)])
async def test_temporary_trouble_is_asked_three_times(sqlite_db, monkeypatch, answer, asked):
    _, _, calls = await unheld(monkeypatch)
    await change_card(**HELD)

    async def broken(*args, **kwargs):
        raise HTTPException(502, answer)

    monkeypatch.setattr(hub_http, "_get", broken)
    for _ in range(5):
        await settle()
    row, = await audit()
    assert len(calls) == asked and row.args.get("tries", 1) == asked


async def test_temporary_trouble_that_passes(sqlite_db, monkeypatch):
    await unheld(monkeypatch)
    await change_card(**HELD)
    read = hub_http._get

    async def broken(*args, **kwargs):
        raise HTTPException(502, "google_unavailable")

    monkeypatch.setattr(hub_http, "_get", broken)
    await settle()
    monkeypatch.setattr(hub_http, "_get", read)
    for _ in range(3):
        await settle()
    assert await results() == ["google_unavailable", "would_mark"]


@pytest.mark.parametrize("late", [
    {"waiting_decision_owner": "owner"}, {"waiting_decision_owner": "dima"}, {"status": "cancelled"},
    {"lease_holder": None}, {"personal": True}, {"recovery_hold": True}])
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
    await change_card(waiting_decision_owner=None, status="open", personal=False,
                      recovery_hold=False, **HELD)
    await settle()
    assert await results() == ["not_admitted", "marked"] and len(google.writes) == 1
