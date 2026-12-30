"""Отменённая выкладка не подтверждает выпуск."""
from __future__ import annotations

from datetime import timedelta

import pytest
from test_office_auto_release import (
    _card,
    _handed,
    _ticks,
    hub,
    quick,
)
from vera_shared.office.auto_release import flow

__all__ = ["hub", "quick"]
pytestmark = pytest.mark.asyncio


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

