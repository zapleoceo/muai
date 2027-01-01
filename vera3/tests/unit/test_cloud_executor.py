"""The cloud session signs in as `claude-cloud` and takes a named card like any other session."""
from __future__ import annotations

from datetime import timedelta

import pytest
import test_short_tools
from dashboard.console import development_sla
from sqlalchemy import update
from test_short_tools import office  # noqa: F401
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.office.name_book import executor_names
from vera_shared.room import tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
CLOUD = "claude-cloud"
SESSION = "claude-cloud-20261230-1842-7f3a9c"
PULL = {"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/1"}


@pytest.fixture(autouse=True)
def cloud_token(monkeypatch):
    monkeypatch.setitem(test_short_tools.TOKENS, CLOUD, "room-cloud-0123456789-0123456789")


async def pm_card(db_factory, project: str, *, personal: bool = False) -> None:
    await tasks.open_task(room="main", task_id="work", title="Work", paths=None, project=project,
                          agent="office_dashboard", auto_pickup=True)
    async with db_factory() as db:
        db.add(Item(kind="office_pm", id="work", body={"project": project, "access_required": True,
                                                       "models": ["opus"]}))
        if personal:
            await db.execute(update(Task).values(personal=True))


@pytest.mark.parametrize("project", ["muai", "AIbroker", "veranda_my", "sim", "sniffer"])
async def test_a_pm_card_goes_from_the_entry_to_the_result(office, sqlite_db, project):  # noqa: F811
    await pm_card(sqlite_db, project)
    async with office() as o:
        entered = await o.call(CLOUD, "hello", model="claude-opus-5-6", session=SESSION, computer="cloud")
        assert entered["name"] == "Claude, облако"
        me = {"instance": entered["instance"], "task_id": "work"}
        taken = await o.call(CLOUD, "task_claim", **me, estimate_hours=1)
        held = {**me, "fencing_token": taken["task"]["fencing_token"]}
        assert (await o.call(CLOUD, "task_update", **held, progress="PR is open", refs=[PULL]))["ok"]
        async with sqlite_db() as db:
            names = await executor_names(db, utc_naive_now())
        done = await o.call(CLOUD, "task_finish", **held, owner_result="Черновик проверен.", note="PR 1")
    assert done["status"] == "done"
    assert names[f"{CLOUD}/{SESSION}"].startswith("Claude, облако") and names["claude"] == "Claude"


async def test_a_personal_card_is_read_taken_and_closed(office, sqlite_db):  # noqa: F811
    await pm_card(sqlite_db, "muai", personal=True)
    async with office() as o:
        me = {"instance": await o.enter(CLOUD, session=SESSION), "task_id": "work"}
        assert (await o.call(CLOUD, "task_get", **me))["task"]["personal"] is True
        taken = await o.call(CLOUD, "task_claim", **me, estimate_hours=1)
        done = await o.call(CLOUD, "task_finish", **me, fencing_token=taken["task"]["fencing_token"],
                            owner_result="Личная карточка закрыта.", note="Приёмка")
    assert done["status"] == "done"


async def test_every_start_needs_its_own_session_name(office):  # noqa: F811
    async with office() as o:
        await o.enter(CLOUD, session=SESSION)
        assert "registration_conflict" in await o.refused(CLOUD, "hello", model="claude-opus-5-6", session=SESSION)
        assert await o.enter(CLOUD, session="claude-cloud-20261230-1843-0b1c2d")


async def test_its_start_counts_as_a_start_of_development(sqlite_db):
    now, key = utc_naive_now(), {"room": office_room(), "task_id": "work"}
    async with sqlite_db() as db:
        db.add(Task(**key, created_by="owner", created_at=now - timedelta(minutes=5), refs=[PULL]))
        db.add(Event(**key, agent=CLOUD, session=SESSION, kind="claimed", at=now - timedelta(seconds=290), data={}))
        await db.flush()
        report = await development_sla.report(db, now - timedelta(days=1), now)
    assert (report.total, report.within) == (1, 1)
