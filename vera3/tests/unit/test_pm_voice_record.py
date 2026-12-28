"""A recording of a talk is not an order for development: PM prepares no brief for it (vera-inbox-637958)."""
import pytest
from dashboard.console import office_pm
from dashboard.console.studio_team import state as st
from vera_shared.inbox.routing_gate import pm_task


@pytest.mark.asyncio
@pytest.mark.parametrize("trusted", [False, True])
async def test_a_recording_gets_no_brief(sqlite_db, trusted):
    assert await pm_task(637958, "muai", "tech", "Исправить пульт", 2, trusted=trusted, recording=True) is None
    assert await st.find(office_pm.KIND, "vera-inbox-637958") is None


@pytest.mark.asyncio
async def test_other_input_still_gets_its_brief(sqlite_db):
    key = await pm_task(637959, "muai", "tech", "Исправить пульт", 2, trusted=True)
    assert key == "vera-inbox-637959" and (await st.require(office_pm.KIND, key))["state"] == "queued"
