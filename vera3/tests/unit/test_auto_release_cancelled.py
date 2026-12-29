"""Снятый GitHub прогон не доказывает ни выпуск, ни повторное падение."""
from __future__ import annotations

from datetime import timedelta

import pytest
from test_office_auto_release import (
    LATER,
    NAME,
    OLD,
    Hub,
    _card,
    _handed,
    _ticks,
    hub,
    quick,
)
from vera_shared.office.auto_release import flow, undo

__all__ = ["hub", "quick"]
pytestmark = pytest.mark.asyncio


async def _released(db, api: Hub) -> None:
    await _handed(db)
    api.run("success", full=False)
    await _ticks(api, 2)
    api.after("success", OLD)
    api.deploy("success")


@pytest.mark.parametrize("retry", [False, True])
async def test_cancelled_full_check_returns_card_without_blame(sqlite_db, quick, monkeypatch, retry: bool) -> None:
    await _released(sqlite_db, quick)
    if retry:
        run = quick.after("failure")
        await quick.tick()
        run.update(status="completed", conclusion="cancelled")
    else:
        run = quick.after("cancelled")
    await quick.tick()
    assert (await _card(sqlite_db)).lease_holder == NAME
    monkeypatch.setattr(flow, "STARTS", timedelta(0))
    await quick.tick()
    card = await _card(sqlite_db)
    assert card.status == "open" and not card.lease_holder
    assert "cancelled" in card.note and run["html_url"] in card.note and "красный" not in card.note
    assert quick.calls == (["merge", "retry"] if retry else ["merge"])


async def test_cancelled_run_never_receives_retry_instead_of_real_failure(sqlite_db, quick) -> None:
    await _released(sqlite_db, quick)
    failure = quick.after("failure")
    cancelled = quick.after("cancelled")
    await quick.tick()
    assert quick.calls == ["merge", "retry"]
    assert failure["run_attempt"] == 2 and cancelled["run_attempt"] == 1
    failure.update(status="completed", conclusion="failure")
    await quick.tick()
    assert quick.calls == ["merge", "retry", "revert"]


@pytest.mark.parametrize("other", ["cancelled", "failure"])
async def test_another_run_is_not_the_retry(sqlite_db, quick, monkeypatch, other: str) -> None:
    await _released(sqlite_db, quick)
    first = quick.after("failure")
    await quick.tick()
    first.update(status="completed", conclusion="cancelled")
    quick.after(other)
    monkeypatch.setattr(undo, "APPEARS", timedelta(0))
    monkeypatch.setattr(flow, "STARTS", timedelta(0))
    await quick.tick()
    card = await _card(sqlite_db)
    assert quick.calls == ["merge", "retry"] and card.status == "open"
    assert ("cancelled" if other == "cancelled" else "результат повтора не подтверждён") in card.note


async def test_new_cancelled_dispatch_does_not_turn_visible_first_failure_into_second(sqlite_db, quick) -> None:
    await _released(sqlite_db, quick)
    first = quick.after("failure")
    await quick.tick()
    # The list still shows the original failure. Only a different dispatch has finished since.
    first.update(status="completed", conclusion="failure", run_attempt=1, run_started_at=first["created_at"])
    quick.after("cancelled")
    await quick.tick()
    assert quick.calls == ["merge", "retry"] and (await _card(sqlite_db)).lease_holder == NAME


async def test_cancelled_deployment_is_reported_as_unconfirmed(sqlite_db, quick, monkeypatch) -> None:
    await _handed(sqlite_db)
    quick.run("success", full=False)
    await _ticks(quick, 2)
    run = quick.deploy("cancelled")
    monkeypatch.setattr(flow, "STARTS", timedelta(0))
    await quick.tick()
    card = await _card(sqlite_db)
    assert card.status == "open" and quick.calls == ["merge"]
    assert "выкладка не подтверждена: cancelled" in card.note and run["html_url"] in card.note


async def test_newer_green_full_check_covers_cancelled_release(sqlite_db, quick) -> None:
    await _released(sqlite_db, quick)
    quick.after("cancelled")
    await quick.tick()
    quick.deploy("success", LATER)
    later = quick.after("success", LATER)
    await quick.tick()
    card = await _card(sqlite_db)
    assert card.status == "done" and later["html_url"] in card.note and quick.calls == ["merge"]
