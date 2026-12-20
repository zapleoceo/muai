"""«Неприменённые отмены» в пульте (R3): список, применение через cancel_by_owner, границы доступа."""
from __future__ import annotations

import json

import pytest
from console_kit import client, console_app
from dashboard.office_scope_record import SCOPE_PREFIX
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.room import tasks

LIST = "/console/api/pending-cancellations"
APPLY = LIST + "/apply"


async def seed_scope(pending: list[str], source: str = "room:12") -> None:
    body = {"pending_owner_cancellations": [{"room": "main", "task_id": t, "source": source} for t in pending],
            "excluded_jira_backlog": [], "current_handoffs": []}
    async with get_session() as s:
        s.add(RoomMessageRow(room="main", message_id=f"scope-{len(pending)}-{source}", from_agent="dot",
                             to_agent="office-dashboard", status="info",
                             body=SCOPE_PREFIX + json.dumps(body)))
        await s.commit()


async def seed_open(*names: str, finish: str | None = None) -> None:
    """Открытые карточки без аренды (захват и возврат в пул); `finish` — статус возврата."""
    for name in names:
        held = await tasks.claim(room="main", task_id=name, agent="codex", lease_seconds=900,
                                 session="s", title=f"Задача {name}")
        await tasks.release(room="main", task_id=name, agent="codex",
                            fencing_token=held["fencing_token"], status=finish or "open")


@pytest.mark.asyncio
async def test_no_scope_record_means_unknown_coverage(sqlite_db):
    async with client(console_app()) as c:
        data = (await c.get(LIST)).json()
    assert data == {"scope_id": None, "count": 0, "items": []}


@pytest.mark.asyncio
async def test_list_shows_only_open_tasks_named_in_the_latest_record(sqlite_db):
    await seed_open("T-a", "T-b")
    await seed_open("T-closed", finish="done")
    await seed_scope(["T-a", "T-b", "T-closed", "T-missing"])
    async with client(console_app()) as c:
        data = (await c.get(LIST)).json()
    assert data["scope_id"] and data["count"] == len(data["items"]) == 2
    assert [i["task_id"] for i in data["items"]] == ["T-a", "T-b"]
    assert data["items"][0]["source"] == "room:12" and data["items"][0]["title"] == "Задача T-a"


async def snapshot(c):
    page = (await c.get(LIST)).json()
    return {"revision": page["scope_id"], "shown": {r["task_id"]: r["updated_at"] for r in page["items"]}}


@pytest.mark.asyncio
async def test_changed_scope_or_unseen_task_refuses_everything(sqlite_db):
    await seed_open("T-a", "T-b")
    await seed_scope(["T-a"])
    async with client(console_app()) as c:
        body = await snapshot(c)
        assert (await c.post(APPLY, json={})).status_code == 422
        assert (await c.post(APPLY, json={**body, "shown": {**body["shown"], "T-b": "x"}})).status_code == 409
        await seed_scope(["T-a", "T-b"])
        assert (await c.post(APPLY, json=body)).status_code == 409
        assert (await c.get(LIST)).json()["count"] == 2


@pytest.mark.asyncio
async def test_changed_second_task_rolls_back_first(sqlite_db):
    await seed_open("T-a", "T-b")
    await seed_scope(["T-a", "T-b"])
    async with client(console_app()) as c:
        body = await snapshot(c)
        stale = {**body, "shown": {**body["shown"], "T-b": "stale"}}
        assert (await c.post(APPLY, json=stale)).status_code == 409
        assert (await c.get(LIST)).json()["count"] == 2
        del body["shown"]["T-b"]
        assert (await c.post(APPLY, json=body)).json() == {"cancelled": 1}
        assert (await c.post(APPLY, json=body)).status_code == 409
        assert (await c.get(LIST)).json()["count"] == 1


@pytest.mark.asyncio
async def test_confirmed_cancellations_include_all_projects(sqlite_db):
    ids = ["vb-1", "T-sim", "T-sniffer"]
    for key, project in zip(ids, ["Veranda", "SIM", "Sniffer"], strict=True):
        held = await tasks.claim(room="main", task_id=key, agent="codex", lease_seconds=600)
        await tasks.update(room="main", task_id=key, agent="codex", fencing_token=held["fencing_token"], project=project)
    await seed_scope(ids)
    async with client(console_app()) as c:
        body = await snapshot(c)
        assert set(body["shown"]) == set(ids)
        assert (await c.post(APPLY, json=body)).json() == {"cancelled": 3}
        assert (await c.get(LIST)).json()["count"] == 0


@pytest.mark.asyncio
async def test_apply_needs_the_owner_session_and_same_origin(sqlite_db):
    await seed_open("T-a")
    await seed_scope(["T-a"])
    async with client(console_app(), signed_in=False) as anon:
        assert (await anon.get(LIST)).status_code == 401
        assert (await anon.post(APPLY, json={})).status_code == 401
    async with client(console_app()) as c:
        evil = await c.post(APPLY, json={}, headers={"origin": "https://evil.example"})
        assert evil.status_code == 403
        assert (await c.get(LIST)).json()["count"] == 1   # ничего не отменено чужим запросом
