"""Права клиентов хаба по одному коннектору: выдача, отзыв из общего права, запись, устаревший экран."""
from __future__ import annotations

import pytest
from console_kit import client, console_app
from dashboard.console.vera.hub_access_rules import (
    access_via,
    change_access,
    grant_all,
)
from vera_shared.db.models_hub import HubAgentRow, HubCategoryRow, HubUpstreamRow
from vera_shared.hub.names import access_level, allowed, tool_allowed

pytestmark = pytest.mark.asyncio
PATH = "/console/api/vera/hub/access"
FOREIGN = {"Origin": "https://elsewhere.example"}
ROWS = [("aib", "broker"), ("aib", "video"), ("vera", "memory"), ("sniffer", "owner"), ("sniffer", "catalog"),
        ("stepan", "stepan")]
KEYS = [f"{project}/{slug}" for project, slug in ROWS]


async def seed(sqlite_db, allow: list[str], *, enabled: bool = True) -> None:
    async with sqlite_db() as db:
        db.add(HubCategoryRow(id="work", title="Работа", sort=1))
        for ident, (project, slug) in enumerate(ROWS, start=1):
            db.add(HubUpstreamRow(id=ident, project=project, slug=slug, title=slug.title(), category_id="work",
                                  url="https://private.example", secret_enc="private", enabled=slug != "video"))
        db.add(HubAgentRow(id=1, name="probe", token_hash="private-hash", token_prefix="vhub_abcd", allow=allow,
                           enabled=enabled, note="private-note"))


async def stored(sqlite_db) -> list[str]:
    async with sqlite_db() as db:
        return list((await db.get(HubAgentRow, 1)).allow)


async def read(api) -> dict:
    reply = await api.get(PATH)
    assert reply.status_code == 200 and "private" not in reply.text
    assert reply.headers["cache-control"].startswith("no-store")
    return reply.json()["clients"][0]


async def put(api, connector: str, level: str, rev: int | None = None, **extra):
    rev = (await read(api))["rev"] if rev is None else rev
    return await api.post(PATH, json={"client_id": 1, "connector_id": connector, "level": level, "expected_rev": rev},
                          **extra)


async def test_only_the_owner_from_the_console_can_read_or_change(sqlite_db):
    await seed(sqlite_db, ["vera"])
    app = console_app()
    async with client(app, signed_in=False) as api:
        assert (await api.get(PATH)).status_code == 401
        assert (await api.post(PATH, json={})).status_code == 401
        assert (await api.post(PATH + "/all", json={})).status_code == 401
    async with client(app) as api:
        rev = (await read(api))["rev"]
        assert (await put(api, "aib/broker", "read", rev, headers=FOREIGN)).status_code == 403
        reply = await api.post(PATH + "/all", json={"client_id": 1, "expected_rev": rev}, headers=FOREIGN)
        assert reply.status_code == 403
    assert await stored(sqlite_db) == ["vera"]


async def test_reading_shows_effective_access_and_changes_nothing(sqlite_db):
    await seed(sqlite_db, ["*", "aib/broker:write"])
    async with client(console_app()) as api:
        body = (await api.get(PATH)).json()
    group = body["categories"][0]
    rows = {row["id"]: row for row in group["connectors"]}
    assert group["title"] == "Работа" and set(rows) == set(KEYS) - {"stepan/stepan"}
    assert [key for key, row in rows.items() if row["separate_write"]] == ["aib/broker"]
    assert [key for key, row in rows.items() if row["exact_only"]] == ["sniffer/owner"]
    assert rows["aib/video"]["state"] == "off"
    probe = body["clients"][0]
    assert set(probe) == {"id", "name", "token_prefix", "enabled", "rev", "access", "last_seen_at"}
    assert probe["access"]["aib/broker"] == {"level": "write", "via": "all"}
    assert probe["access"]["vera/memory"] == {"level": "read", "via": "all"}
    assert probe["access"]["sniffer/owner"] == {"level": "none", "via": ""}
    assert await stored(sqlite_db) == ["*", "aib/broker:write"]


async def test_grant_adds_the_exact_connector_and_revoke_removes_it(sqlite_db):
    await seed(sqlite_db, ["vera"])
    async with client(console_app()) as api:
        first = await put(api, "sniffer/owner", "read")
        assert first.status_code == 200 and first.headers["cache-control"].startswith("no-store")
        assert first.json()["client"]["access"]["sniffer/owner"] == {"level": "read", "via": "exact"}
        assert await stored(sqlite_db) == ["sniffer/owner", "vera"]
        # ответ уже несёт новую отметку: следующий переключатель работает без перечитывания
        rev = first.json()["client"]["rev"]
        assert (await put(api, "sniffer/owner", "none", rev)).status_code == 200
    assert await stored(sqlite_db) == ["vera"]


async def test_revoke_from_everything_keeps_every_other_right(sqlite_db):
    await seed(sqlite_db, ["*", "aib/broker:write", "sniffer/owner"])
    async with client(console_app()) as api:
        reply = await put(api, "vera/memory", "none")
        assert reply.json()["client"]["access"]["vera/memory"]["level"] == "none"
    assert await stored(sqlite_db) == ["aib/broker", "aib/broker:write", "aib/video", "sniffer/catalog",
                                       "sniffer/owner", "stepan/stepan"]


async def test_revoke_from_a_project_touches_only_that_project(sqlite_db):
    await seed(sqlite_db, ["aib", "vera", "sniffer/owner"])
    async with client(console_app()) as api:
        assert (await put(api, "aib/broker", "none")).status_code == 200
    assert await stored(sqlite_db) == ["aib/video", "sniffer/owner", "vera"]


async def test_write_is_separate_and_steps_back_to_reading(sqlite_db):
    await seed(sqlite_db, [])
    async with client(console_app()) as api:
        assert (await put(api, "aib/broker", "write")).json()["client"]["access"]["aib/broker"]["level"] == "write"
        assert tool_allowed(await stored(sqlite_db), "aib", "broker", "run")
        assert (await put(api, "aib/broker", "read")).status_code == 200
        assert await stored(sqlite_db) == ["aib/broker"]
        assert not tool_allowed(await stored(sqlite_db), "aib", "broker", "run")
        assert (await put(api, "aib/broker", "write")).status_code == 200
        assert (await put(api, "aib/broker", "none")).status_code == 200
        assert await stored(sqlite_db) == []
        assert (await put(api, "vera/memory", "write")).status_code == 422


async def test_a_stale_screen_cannot_overwrite_a_newer_change(sqlite_db):
    await seed(sqlite_db, ["vera"])
    async with client(console_app()) as api:
        old = (await read(api))["rev"]
        assert (await put(api, "aib/video", "read", old)).status_code == 200
        assert (await put(api, "vera/memory", "none", old)).status_code == 409
        reply = await api.post(PATH + "/all", json={"client_id": 1, "expected_rev": old})
        assert reply.status_code == 409
        assert await stored(sqlite_db) == ["aib/video", "vera"]
        # сервер под тем же именем заменили: прежний экран говорил о другом коннекторе
        seen = (await read(api))["rev"]
        async with sqlite_db() as db:
            (await db.get(HubUpstreamRow, 1)).access_generation = 9
        assert (await put(api, "aib/broker", "read", seen)).status_code == 409


async def test_disabled_client_is_edited_but_stays_disabled(sqlite_db):
    await seed(sqlite_db, ["vera"], enabled=False)
    async with client(console_app()) as api:
        assert (await read(api))["enabled"] is False
        reply = await put(api, "aib/video", "read")
        assert reply.status_code == 200 and reply.json()["client"]["enabled"] is False
    assert await stored(sqlite_db) == ["aib/video", "vera"]


async def test_unknown_targets_and_broad_rights_are_refused(sqlite_db):
    await seed(sqlite_db, ["vera"])
    async with client(console_app()) as api:
        rev = (await read(api))["rev"]
        for connector in ("stepan/stepan", "aib/unknown", "personal"):
            assert (await put(api, connector, "read", rev)).status_code == 404
        assert (await put(api, "*", "read", rev)).status_code == 422
        body = {"client_id": 2, "connector_id": "aib/video", "level": "read", "expected_rev": rev}
        assert (await api.post(PATH, json=body)).status_code == 404
        assert (await api.post(PATH, json={**body, "client_id": 1, "allow": ["*"]})).status_code == 422
        assert (await api.post(PATH, json={**body, "client_id": 1, "expected_rev": str(rev)})).status_code == 422
    assert await stored(sqlite_db) == ["vera"]


async def test_all_current_connectors_are_written_out_without_the_star(sqlite_db):
    await seed(sqlite_db, ["vera"])
    async with client(console_app()) as api:
        rev = (await read(api))["rev"]
        reply = await api.post(PATH + "/all", json={"client_id": 1, "expected_rev": rev})
        assert reply.status_code == 200
    assert await stored(sqlite_db) == ["aib/broker", "aib/video", "sniffer/catalog", "vera"]


async def test_the_settings_form_does_not_touch_rights(sqlite_db):
    await seed(sqlite_db, ["*", "sniffer/owner"])
    async with client(console_app()) as api:
        reply = await api.post("/console/api/vera/hub/agent", json={"id": 1, "enabled": False})
        assert reply.status_code == 200
        missing = await api.post("/console/api/vera/hub/agent", json={"id": 9, "enabled": False})
        assert missing.status_code == 404
        noted = await api.post("/console/api/vera/hub/agent", json={"id": 1, "note": "new"})
        assert noted.status_code == 200
    async with sqlite_db() as db:
        row = await db.get(HubAgentRow, 1)
        assert (row.enabled, row.note, row.allow) == (False, "new", ["*", "sniffer/owner"])


@pytest.mark.parametrize("allow", [["*"], ["aib"], ["*", "aib/broker:write"], ["aib", "aib/broker:write", "sniffer"],
                                   ["aib/broker", "sniffer/owner", "old-entry"], []])
@pytest.mark.parametrize("target", KEYS)
async def test_every_revoke_changes_exactly_one_connector(allow, target):
    after = change_access(allow, target, "none", KEYS)
    assert access_level(after, target) == "none" and access_via(after, target) == ""
    for key in KEYS:
        if key != target:
            assert access_level(after, key) == access_level(allow, key), key
    assert ("old-entry" in after) == ("old-entry" in allow)
    assert "*" not in grant_all(after, KEYS) or "*" in after
    assert all(allowed(grant_all(after, KEYS), *key.split("/")) for key in KEYS
               if key not in {"sniffer/owner", "stepan/stepan"})


async def test_stale_room_link_cannot_change_access_with_current_revision(sqlite_db):
    await seed(sqlite_db, ["vera"])
    async with client(console_app()) as api:
        rev = (await read(api))["rev"]
        payload = {"client_id": 1, "connector_id": "sniffer/owner", "level": "read",
                   "expected_rev": rev, "room_ref": "0" * 64}
        assert (await api.post(PATH, json=payload)).status_code == 409
        assert await stored(sqlite_db) == ["vera"]
