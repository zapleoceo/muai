"""Synthetic data only: owner, MCP and replay of a family archive."""
from __future__ import annotations

import pytest
from console_kit import client, console_app
from sqlalchemy import select
from vera_shared import family
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item

pytestmark = pytest.mark.asyncio
BASE = "/console/api/family"


async def test_family_owner_and_agent_share_current_revisions(sqlite_db):
    app = console_app()
    async with client(app, signed_in=False) as api:
        assert (await api.get(BASE)).status_code == 401
        assert (await api.post(BASE + "/people", json={})).status_code == 401
    source = await family.save("sources", {"title": "Fixture", "url": "https://example.invalid/doc"}, actor="fixture")
    async with client(app) as api:
        path = BASE + "/people"
        assert (await api.post(path, headers={"origin": "https://other.invalid"}, json={})).status_code == 403
        body = {"name": "A", "birth": "circa 1900", "source_ids": [source["id"]]}
        p = (await api.post(path, json=body)).json()
        assert p["rev"] == 1 and p["actor"] == "owner"
        result = await api.get(BASE)
        assert result.headers["cache-control"] == "no-store"
        assert result.json() == {"sources": [source], "people": [p], "relations": []}
        patch = {**body, "id": p["id"], "rev": 1, "confidence": "partial"}
        async with get_session() as db:
            edited = await family.save("people", patch, actor="fixture", session=db)
        assert edited["rev"] == 2 and edited["actor"] == "fixture"
        stale = await api.post(path, json=patch)
        assert stale.status_code == 409
        assert (await api.get(BASE)).json()["people"] == [edited]
    async with get_session() as db:
        assert await db.scalar(select(Item.body).where(Item.kind == "family_history")) == p


async def test_family_rejects_unsafe_or_unknown_input_without_echo(sqlite_db):
    async with client(console_app()) as api:
        for key, fields in [
            ("people", {"actor": "hidden", "name": "A"}),
            ("people", {"name": "hidden", "rev": 7}),
            ("people", {"name": "hidden", "source_ids": ["0" * 32]}),
            ("people", {"name": "hidden", "id": "0" * 32, "rev": 1}),
            ("sources", {"title": "hidden", "url": "javascript:alert(42)"}),
            ("sources", {"title": "hidden", "url": "https://abc:xyz@example.invalid"}),
            ("unsupported", {"name": "hidden"}),
        ]:
            reply = await api.post(f"{BASE}/{key}", json=fields)
            assert reply.status_code in {404, 409, 422}
            assert "hidden" not in reply.text
        assert not any((await api.get(BASE)).json().values())


async def test_family_validates_links_and_parent_cycles(sqlite_db):
    a, b, c = [(await family.save("people", {"name": x}, actor="fixture"))["id"] for x in "ABC"]

    async def edge(first, second, kind="parent", **kw):
        return await family.save("relations", {"from_id": first, "to_id": second, "kind": kind, **kw},
                                 actor="fixture")

    await edge(a, b)
    await edge(b, c)
    partner = await edge(a, c, "partner")
    for args in [(a, a), (a, "0" * 32), (a, b), (c, a), (c, a, "partner")]:
        with pytest.raises(family.FamilyError):
            await edge(*args)
    with pytest.raises(family.FamilyError):
        await edge(c, a, id=partner["id"], rev=1)
    assert len((await family.read_tree())["relations"]) == 3


async def test_family_import_is_atomic_and_never_overwrites_newer_edits(sqlite_db):
    fixture = {
        "sources": [{"id": "S", "title": "Fixture"}],
        "people": [{"id": "A", "name": "A", "source_ids": ["S"]}, {"id": "B", "name": "B"}],
        "relations": [{"id": "R", "from_id": "A", "to_id": "B", "kind": "parent", "source_ids": ["S"]}],
    }

    async def load(apply):
        return await family.import_tree(fixture, actor="import", origin="test1", apply=apply)

    assert await load(False) == {"created": 4, "unchanged": 0, "conflicts": 0, "applied": False}
    assert not any((await family.read_tree()).values())
    assert (await load(True))["applied"]
    assert await load(True) == {"created": 0, "unchanged": 4, "conflicts": 0, "applied": True}
    tree = await family.read_tree()
    p = next(x for x in tree["people"] if x["name"] == "A")
    assert tree["relations"][0]["from_id"] == p["id"]
    assert p["source_ids"] == tree["relations"][0]["source_ids"] == [tree["sources"][0]["id"]]
    await family.save("people", {"id": p["id"], "name": "Edited", "rev": 1}, actor="fixture")
    fixture["people"].append({"id": "C", "name": "C"})
    assert await load(True) == {"created": 1, "unchanged": 3, "conflicts": 1, "applied": False}
    fixture["people"].append({"id": "C", "name": "D"})
    with pytest.raises(family.FamilyError):
        await load(True)
    assert {x["name"] for x in (await family.read_tree())["people"]} == {"Edited", "B"}
