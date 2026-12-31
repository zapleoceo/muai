from __future__ import annotations

from datetime import UTC, datetime

import pytest
from vera_shared.telegram_schedule_time import schedule_utc

NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(("value", "zone", "hour"), [
    ("2026-10-25T02:30+02:00", "Europe/Berlin", 0),
    ("2026-10-25T02:30+01:00", "Europe/Berlin", 1),
    ("2026-10-25T03:30", "Europe/Berlin", 2),
    ("2026-10-25T08:15+05:45", None, 2),
])
def test_exact_instant(value: str, zone: str | None, hour: int) -> None:
    assert schedule_utc(value, zone, now=NOW) == datetime(2026, 10, 25, hour, 30, tzinfo=UTC)


@pytest.mark.parametrize(("value", "zone"), [
    ("2026-03-29T02:30", "Europe/Berlin"),
    ("2026-10-25T02:30", "Europe/Berlin"),
    ("2026-10-25T02:30+03:00", "Europe/Berlin"),
    ("2026-10-25T02:30", None),
    ("2026-10-25T02:30", "Missing/Zone"),
    ("2026-01-01T00:00:09Z", None),
    ("2038-01-19T03:14:06Z", None),
    ("2025-12-31T23:59Z", None),
    ("2026-01-01T00:00Z", None),
    ("2026-10-25T02:30+04:99", None),
])
def test_invalid_schedule(value: str, zone: str | None) -> None:
    with pytest.raises(ValueError):
        schedule_utc(value, zone, now=NOW)
