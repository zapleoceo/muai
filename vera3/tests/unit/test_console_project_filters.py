"""Display areas do not change dispatch or the private task projection."""
from datetime import timedelta

import pytest
from console_kit import client, console_app
from dashboard.console.areas import area_of, load_rules
from dashboard.console.inbox import feed
from test_inbox_dispatch import add, event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def _task(key, project, status="done", *, age=1):
    return RoomTaskRow(room="main", task_id=key, created_by="dot", project=project,
                       status=status, updated_at=utc_naive_now() - timedelta(days=age))


async def test_board_alias_filter_precedes_archive_limit(sqlite_db):
    await add(sqlite_db, *(_task(f"recent-{i}", "Vera") for i in range(60)),
              *(_task(f"old-{i}", "SiNtOS" if i % 2 else "IT STEP", age=7) for i in range(28)),
              _task("sim", "SIM", age=8), _task("none", None), _task("cancel", "SIM", "cancelled"))
    url = "/console/api/queue/completed"
    async with client(console_app()) as owner:
        async def get(**params):
            response = await owner.get(url, params=params)
            assert response.status_code == 200
            return response.json()

        count = await get(area="work", count_only=True)
        assert count["total"] == 29 and not count["items"]
        first = await get(area="work", project="itstep")
        assert len(first["items"]) == 25 and first["total"] == 28
        second = await get(area="work", project="sinos", before=first["next"])
        assert second["next"] is None
        assert {r["task_id"] for r in first["items"] + second["items"]} == {f"old-{i}" for i in range(28)}
        assert (await get(project="muai"))["total"] == 60
        assert (await get(project="-"))["total"] == 1
        assert (await get(area="personal", project="SIM"))["total"] == 0
        assert (await get(area="work", project="sim"))["items"][0]["area"] == "personal"
        assert (await owner.get(url, params={"area": "invalid"})).status_code == 422


async def test_history_area_precedes_scan_window_and_paging(sqlite_db, monkeypatch):
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", "payments+1@example.invalid")
    at = utc_naive_now() - timedelta(days=90)
    await add(sqlite_db, *(event(i, project="Vera", at=at) for i in range(101, 812)),
              *(event(i, project="SIM" if i % 2 else "SinOS", at=at) for i in range(1, 33)),
              event(33, source="gmail", at=at, meta={"to": "payments+1@example.invalid"}),
              event(34, project="sim", status="hidden", at=at))
    async with client(console_app()) as owner:
        url = "/console/api/inbox"
        params = {"area": "work", "decision": "history"}
        first = (await owner.get(url, params=params)).json()
        assert [r["id"] for r in first["items"]] == [str(i) for i in range(32, 2, -1)]
        second = (await owner.get(url, params={**params, "before": first["next"]})).json()
        assert [r["id"] for r in second["items"]] == ["2", "1"]
        assert second["next"] is None
        oldest = (await owner.get(url, params={**params, "project": "itstep", "oldest": True})).json()
        assert [r["id"] for r in oldest["items"]] == [str(i) for i in range(2, 33, 2)]
        assert (await owner.get(url, params={"area": "invalid"})).status_code == 422
    mail = await feed.inbox("gmail", "history", "", "", project="veranda", area="personal")
    assert [r["id"] for r in mail["items"]] == ["33"]


async def test_work_without_project_uses_the_source_and_preserves_no_project_filter(sqlite_db):
    await add(sqlite_db, event(1, source="slack", project=None), event(2, project=None),
              event(3, source="slack", project="misc"))
    work = await feed.inbox("", "history", "", "", area="work", project="-")
    assert [row["id"] for row in work["items"]] == ["1"]
    personal = await feed.inbox("", "history", "", "", area="personal", project="-")
    assert [row["id"] for row in personal["items"]] == ["2"]


async def test_inbox_keeps_protected_tasks_hidden_and_updates_totals(sqlite_db):
    sim = _task("visible-sim", "SIM", "open")
    assert area_of(sim, load_rules()) == "personal"
    await add(sqlite_db, sim, _task("protected", "STEPAN", "open"), _task("private", "muai", "open"))
    work = await feed.inbox("", "open", "", "", area="work")
    assert work["restricted_work"] and work["counts"]["open"] == 1
    assert [r["task"]["task_id"] for r in work["items"]] == ["visible-sim"]
    hidden = await feed.inbox("", "open", "", "", area="work", project="itstep")
    assert hidden["restricted_work"] and not hidden["items"]
    personal = await feed.inbox("", "open", "", "", area="personal", project="Vera")
    assert not personal["restricted_work"] and personal["counts"]["open"] == 1
    assert [r["task"]["task_id"] for r in personal["items"]] == ["private"]
