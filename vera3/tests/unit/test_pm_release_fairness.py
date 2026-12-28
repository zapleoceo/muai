"""Passive PR evidence uses one real four-call budget per sweep, with local HTTP fixtures."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from dashboard import pm_release_wait as pm
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.janitor import github
from vera_shared.office.janitor.prs import PrRef, PrStatus
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
ROOT = "https://github.com/zapleoceo/muai/pull/"


async def seed(*numbers: int) -> datetime:
    now = utc_naive_now()
    async with get_session() as db:
        for index, number in enumerate(numbers):
            db.add(RoomTaskRow(room="main", task_id=str(index), project="muai", created_by="agent",
                               status="open", waiting_reason=f"Выпуск PR {ROOT}{number}",
                               waiting_until=now - timedelta(hours=2) + timedelta(minutes=index)))
    return now


def mock_http(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    # Use the production client, including its cache, error handling and request counter.
    monkeypatch.setattr(pm, "_checked_at", None)
    monkeypatch.setattr(pm, "_turns", {})
    monkeypatch.setattr(github, "_cache", github.PrStatusCache())

    async def fetch(refs: list[PrRef], *, calls: int) -> dict[PrRef, PrStatus | None]:
        assert calls == 4
        return await github.pr_statuses(refs, calls=calls, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(pm, "pr_statuses", fetch)


@pytest.mark.parametrize("error", [503, 429])
async def test_permanent_failures_cannot_starve_other_prs(
    sqlite_db: Any, monkeypatch: pytest.MonkeyPatch, error: int
) -> None:
    now = await seed(1, 2, 3, 4, 5, 5)
    requested = []

    def handle(request: httpx.Request) -> httpx.Response:
        number = int(request.url.path.rsplit("/", 1)[1])
        requested.append(number)
        if number == 5:
            return httpx.Response(200, json={"merged": False, "state": "open"})
        return httpx.Response(error)

    mock_http(monkeypatch, handle)
    for index in range(5):
        before = len(requested)
        await pm.refresh_release_waits("main", now + index * pm.CHECK_EVERY)
        assert 0 < len(requested) - before <= (1 if error == 429 and 5 not in requested else 4)
    assert requested.count(5) == 1
    async with get_session() as db:
        events = list(await db.scalars(select(RoomTaskEventRow)))
        assert sorted(e.task_id for e in events) == ["4", "5"]
        assert all(e.data["action"] == "pr_release_wait" for e in events)
        assert (await db.get(RoomTaskRow, ("main", "0"))).waiting_reason == f"Выпуск PR {ROOT}1"


async def test_partial_deploy_check_gets_a_full_turn_without_repeating_cached_reads(
    sqlite_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = await seed(1, 2, 3, 4)
    paths = []

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/muai/")[1]
        paths.append(path)
        if path == "pulls/1":
            return httpx.Response(503)
        if path == "pulls/2":
            return httpx.Response(200, json={"merged": False, "state": "open"})
        if path == "pulls/3":
            return httpx.Response(200, json={"merged": True, "merge_commit_sha": "a" * 40})
        if path == "actions/runs":
            return httpx.Response(200, json={"workflow_runs": [
                {"id": i, "conclusion": "success", "html_url": f"https://example.org/{i}"} for i in (7, 8)]})
        if path.endswith("/jobs"):
            job = "deploy" if path == "actions/runs/8/jobs" else "build"
            return httpx.Response(200, json={"jobs": [{"name": job, "conclusion": "success"}]})
        return httpx.Response(200, json={"merged": False, "state": "open"})

    mock_http(monkeypatch, handle)
    await pm.refresh_release_waits("main", now)
    await pm.refresh_release_waits("main", now + timedelta(minutes=4))
    assert paths == ["pulls/1", "pulls/2", "pulls/3", "actions/runs"]
    async with get_session() as db:
        assert (await db.get(RoomTaskRow, ("main", "2"))).waiting_reason == f"Выпуск PR {ROOT}3"
        assert "открыт" in (await db.get(RoomTaskRow, ("main", "1"))).waiting_reason
    paths.clear()
    await pm.refresh_release_waits("main", now + pm.CHECK_EVERY)
    assert paths == ["pulls/3", "actions/runs", "actions/runs/7/jobs", "actions/runs/8/jobs"]
    async with get_session() as db:
        assert "выкладка подтверждена" in (await db.get(RoomTaskRow, ("main", "2"))).waiting_reason
    paths.clear()
    await pm.refresh_release_waits("main", now + 2 * pm.CHECK_EVERY)
    assert paths == ["pulls/4", "pulls/1"]


async def test_partial_mapping_and_changed_waiters_keep_the_next_unfinished_pr_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refs = [PrRef("zapleoceo/muai", i) for i in range(1, 6)]
    a, b, c, d, e = refs
    batches = []

    async def fetch(keys: list[PrRef], *, calls: int) -> dict[PrRef, PrStatus | None]:
        batches.append(keys)
        return {a: None, b: PrStatus(False, False, state="open")} if len(batches) == 1 else {}

    monkeypatch.setattr(pm, "_turns", {})
    monkeypatch.setattr(pm, "pr_statuses", fetch)
    monkeypatch.setattr(github, "_cache", github.PrStatusCache())
    await pm._check("main", [a, a, b, c, d])
    await pm._check("main", [e, a, b, c])
    assert batches == [[a, b, c, d], [c, a, e, b]]


@pytest.mark.parametrize("bad_run", [False, True])
async def test_invalid_body_does_not_discard_a_previous_success(
    sqlite_db: Any, monkeypatch: pytest.MonkeyPatch, bad_run: bool
) -> None:
    now = await seed(1, 2)
    paths = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path.rsplit("/", 1)[1])
        if bad_run and paths[-1] == "runs":
            return httpx.Response(200, json={"workflow_runs": [None]})
        if bad_run and paths[-1] == "1":
            return httpx.Response(200, json={"merged": True, "merge_commit_sha": "c"*40})
        if paths[-1] == "1":
            return httpx.Response(200, content=b"broken")
        return httpx.Response(200, json={"merged": False, "state": "open"})

    mock_http(monkeypatch, handle)
    await pm.refresh_release_waits("main", now)
    await pm.refresh_release_waits("main", now + pm.CHECK_EVERY)
    assert paths == (["1", "runs", "2", "1", "runs"] if bad_run else ["1", "2", "1"])
    async with get_session() as db:
        assert "открыт" in (await db.get(RoomTaskRow, ("main", "1"))).waiting_reason
        assert (await db.get(RoomTaskRow, ("main", "0"))).waiting_reason == f"Выпуск PR {ROOT}1"
