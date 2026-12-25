"""A PM card goes only to a live session with the recommended family, or a stronger one, and a confirmed quota."""
from datetime import UTC, datetime, timedelta

import pytest
from dashboard.console.inbox import selection
from office_pm_helpers import listening, quota
from test_inbox_dispatch import add
from test_inbox_routing import here
from test_pm_access_delivery import _grant
from test_pm_complexity import ASTRA, SOL, SONNET, TERRA, _profile
from vera_shared.office import pm_models
from vera_shared.timeutil import utc_naive_now

OPUS = "claude-opus-5-6"
NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)


@pytest.mark.parametrize(("model", "models", "fit"), [
    (ASTRA, ("astra", "opus"), 0), (OPUS, ("astra", "opus"), 0),
    (SOL, ("astra", "opus"), None), (TERRA, ("sonnet", "sol"), None),
    (OPUS, ("sonnet", "sol"), 1), (SONNET, ("terra", "haiku"), 1),
    ("unknown-model", ("terra", "haiku"), None), (None, ("terra", "haiku"), None), (ASTRA, (), None),
])
def test_family_or_a_stronger_reserve(model, models, fit):
    assert pm_models.model_fit(model, models) == fit


@pytest.mark.parametrize(("state", "limits", "left"), [
    ("ok", None, None), ("ok", [], None), ("ok", [{"percent_used": "40"}], None),
    ("ok", [{"percent_used": 40}], 60.0), ("ok", [{"percent_used": 40}, {"percent_used": 95}], 5.0),
    ("exhausted", [{"percent_used": 10}], 0.0), ("low", [{"percent_used": 120}], 0.0),
    # A window past its reset is full again, one still before it keeps its use.
    ("ok", [{"percent_used": 100, "resets_at": "2026-12-25T11:00:00+00:00"}], 100.0),
    ("ok", [{"percent_used": 95, "resets_at": "2026-12-25T13:00:00Z"}], 5.0),
])
def test_quota_is_known_only_from_a_report(state, limits, left):
    assert pm_models.quota_left(state, limits, NOW) == left


@pytest.mark.parametrize(("left", "able"), [(None, False), (9.9, False), (10.0, True), (60.0, True)])
def test_unknown_or_low_quota_never_takes_a_card(left, able):
    assert pm_models.enough(ASTRA, ("astra", "opus"), left) is able
    assert not pm_models.enough(SOL, ("astra", "opus"), left)


async def _session(sqlite_db, name, model, *rows):
    await add(sqlite_db, listening(_profile(name, model), utc_naive_now()), here(name))
    if rows:
        await add(sqlite_db, *rows)


@pytest.mark.asyncio
async def test_only_a_suitable_session_with_a_quota_is_a_route(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "Weak", SOL, quota("Weak", used=10))
    await _session(sqlite_db, "Low", ASTRA, quota("Low", used=95))
    await _session(sqlite_db, "Unknown", ASTRA)
    await _session(sqlite_db, "Foreign", ASTRA, quota("Foreign", principal="claude"))
    await _session(sqlite_db, "Archived", ASTRA, quota("Archived", status="offline"))
    await _session(sqlite_db, "Strong", OPUS, quota("Strong", used=60))
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, utc_naive_now(), "Vera", "Добавить поле", models=("astra", "opus"))
        plain = await selection.pm_routes(db, utc_naive_now(), "Vera", "Добавить поле")
    assert list(routes) == ["Strong"]
    assert routes["Strong"].quota == 40.0 and not routes["Strong"].reserve
    # Without a brief nothing changes for the other hand-outs.
    assert {"Weak", "Unknown", "Strong"} <= set(plain)


@pytest.mark.asyncio
async def test_recommended_family_before_a_stronger_reserve_and_free_before_paid(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "Reserve", OPUS, quota("Reserve", used=0))
    await _session(sqlite_db, "Paid", SONNET, quota("Paid", used=50, runtime="aibroker-paid"))
    await _session(sqlite_db, "Local", SOL, quota("Local", used=50))
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, utc_naive_now(), "Vera", "Добавить поле", models=("sonnet", "sol"))
    assert list(routes) == ["Local", "Paid", "Reserve"]
    assert routes["Reserve"].reserve and not routes["Local"].reserve


@pytest.mark.asyncio
async def test_the_owner_choice_is_not_judged(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "Chosen", SOL)
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, utc_naive_now(), "Vera", "Добавить поле", manual="Chosen",
                                           models=("astra", "opus"))
    assert list(routes) == ["Chosen"]


def test_the_reason_names_the_model_and_not_the_session():
    route = selection._Route("dot", OPUS, utc_naive_now() - timedelta(minutes=1), "Acer_Vera", True, 42.4, True)
    why = selection.route_reason(route)
    assert OPUS in why and "42%" in why and "резерв" in why and "общий пул" in why
    assert "acer" not in why.casefold()
    waiting = selection.waiting_for(["astra", "opus"])
    assert waiting.startswith("Ожидает исполнителя") and "Astra / Opus" in waiting and "10%" in waiting
