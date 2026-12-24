"""H1: категории хаба, поля каталога коннекторов и `/hub/status` — единый источник «N из M»."""
from __future__ import annotations

import time
from datetime import datetime

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import live_topics
from hub_support import HUB_KEY, SECRET, FakeUpstream, router, row
from vera_hub.app import STATUS_PATH, build_app
from vera_hub.upstreams import Registry
from vera_shared.db.models_hub import HubCategoryRow
from vera_shared.hub.check_request import check_signature
from vera_shared.hub.names import HubNameError
from vera_shared.hub.repo_categories import list_categories, save_category
from vera_shared.hub.repo_upstreams import list_upstreams, save_upstream, set_health
from vera_shared.hub.spec import UpstreamSpec
from vera_shared.hub.status import (
    NOT_CHECKED,
    build_status,
    connector_state,
    public_error,
)

CHECKED = datetime(2026, 12, 19, 9, 0)


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)


def test_connector_states_follow_the_contract():
    assert connector_state(row(1, "vera", "memory", "http://mcp", health="ok",
                               health_at=CHECKED)) == ("ok", "")
    assert connector_state(row(2, "personal", "telegram", "", enabled=False)) == ("off", "")
    assert connector_state(row(3, "aib", "video", "https://v", auth_kind="bearer")) \
        == ("no_secret", "")
    assert connector_state(row(4, "stepan", "stepan", "", transport="stdio"))[0] == "off"
    assert connector_state(row(5, "sniffer", "catalog", "https://c", health="unknown")) \
        == ("down", NOT_CHECKED)
    assert connector_state(row(6, "sniffer", "personal", "https://p", health="down",
                               health_at=CHECKED, health_error="timeout: slow")) \
        == ("down", "не ответил вовремя")


def test_visible_error_never_carries_addresses_or_provider_text():
    assert public_error("down: upstream refused credentials (401)") \
        == "отказал в доступе: проверьте ключ (HTTP 401)"
    lacks = "down: upstream needs scopes (403): user:read, account:read"
    assert public_error(lacks) == "ключ верный, не хватает прав: user:read, account:read (HTTP 403)"
    assert public_error("down: upstream needs scopes (403): ") == "ключ верный, не хватает прав (HTTP 403)"
    signed = row(1, "vera", "cloudflare", "https://c", auth_kind="oauth", secret_enc="x", health="down",
                 health_at=CHECKED, health_error=lacks)
    assert connector_state(signed)[1] \
        == "вход выполнен, не хватает прав: user:read, account:read (HTTP 403)"
    assert public_error("down: upstream HTTP 503") == "недоступен (HTTP 503)"
    leaky = ("rpc: token https://u:p@crm.example/mcp?key=SECRET rejected 403",
             "down: upstream unreachable: ConnectError https://x.example/?t=SECRET",
             "weird https://a:b@h/ 500", "")
    assert public_error("down: upstream unreachable: ConnectError host:443") == "недоступен"
    for raw in leaky:
        shown = public_error(raw)
        assert "SECRET" not in shown and "http" not in shown and "@" not in shown


def test_status_groups_by_category_and_counts_ok():
    cats = [HubCategoryRow(id="memory", title="Память", sort=10),
            HubCategoryRow(id="money", title="Деньги", sort=30)]
    rows = [row(1, "vera", "memory", "http://mcp", health="ok", health_at=CHECKED,
                category_id="memory", tool_count=9, last_ok_at=CHECKED, latency_ms=40),
            row(2, "sniffer", "catalog", "https://c", health="down", health_at=CHECKED,
                category_id="gone"),
            row(3, "personal", "telegram", "", enabled=False, category_id=None)]
    status = build_status(cats, rows)
    assert (status["total"], status["ok"]) == (3, 1)
    assert (status["connected"], status["down"], status["not_connected"], status["pending"]) == (2, 1, 1, 0)
    assert [c["id"] for c in status["categories"]] == ["memory", "money", "other"]
    memory = status["categories"][0]["connectors"][0]
    assert memory["id"] == "vera/memory" and memory["tools"] == 9
    assert memory["last_ok_at"] == "2026-12-19T09:00:00Z" and memory["latency_ms"] == 40
    assert status["categories"][1]["connectors"] == []
    assert {c["id"] for c in status["categories"][2]["connectors"]} == {
        "sniffer/catalog", "personal/telegram"}


def test_health_never_stores_the_upstream_error_text():
    from vera_hub.errors import UpstreamError
    from vera_hub.health import stored_error
    assert stored_error(UpstreamError("rpc", "key SECRET https://u:p@h/")) \
        == "rpc: upstream returned an error"
    assert stored_error(UpstreamError("timeout", "upstream timed out")) == "timeout: upstream timed out"


def test_real_other_category_takes_uncategorized_without_a_duplicate():
    cats = [HubCategoryRow(id="memory", title="Память", sort=10),
            HubCategoryRow(id="other", title="Прочее", sort=90)]
    rows = [row(1, "vera", "memory", "http://mcp", category_id="other"),
            row(2, "sniffer", "catalog", "https://c", category_id=None),
            row(3, "aib", "video", "https://v", category_id="gone")]
    status = build_status(cats, rows)
    assert [c["id"] for c in status["categories"]] == ["memory", "other"]
    assert status["categories"][1]["title"] == "Прочее"
    assert len(status["categories"][1]["connectors"]) == 3 and status["total"] == 3


def test_catalog_fields_are_validated():
    UpstreamSpec("vera", "memory", url="http://mcp", category_id="memory",
                 direct_for=[" остатки ", ""], cache_ttl_s=0).validate()
    for kwargs in ({"category_id": "Bad!"}, {"summary": "x" * 201},
                   {"direct_for": ["t"] * 21}, {"cache_ttl_s": 3601}):
        with pytest.raises(HubNameError):
            UpstreamSpec("vera", "memory", url="http://mcp", **kwargs).validate()


@pytest.mark.asyncio
async def test_categories_and_health_round_trip(sqlite_db):
    await save_category("money", "Деньги", 30)
    await save_category("money", "Финансы", 5)
    await save_category("memory", "Память", 10)
    assert [(c.id, c.title) for c in await list_categories()] == [
        ("money", "Финансы"), ("memory", "Память")]
    with pytest.raises(HubNameError):
        await save_category("money", " ")
    uid = await save_upstream(UpstreamSpec("vera", "memory", url="http://mcp:8000/mcp",
                                           category_id="memory", summary="Память",
                                           direct_for=["факты"]))
    await set_health(uid, "ok", "", 7, 120)
    await set_health(uid, "down", "timeout: x")
    stored = (await list_upstreams())[0]
    assert stored.last_ok_at is not None and stored.latency_ms == 120
    assert stored.health == "down" and stored.direct_for == ["факты"]


@pytest.mark.asyncio
async def test_console_status_and_hub_topic(sqlite_db):
    before = (await live_topics.probe_all())["hub"]
    await save_category("memory", "Память", 10)
    uid = await save_upstream(UpstreamSpec("vera", "memory", url="http://mcp:8000/mcp",
                                           auth_kind="bearer", category_id="memory"),
                              secret=SECRET)
    await set_health(uid, "ok", "", 3, 15)
    after = (await live_topics.probe_all())["hub"]
    assert after != before
    await set_health(uid, "ok", "", 3, 18)
    assert (await live_topics.probe_all())["hub"] == after, "проверка без перемен не будит"
    async with client(console_app()) as c:
        body = (await c.get("/console/api/hub/status")).json()
        assert (body["total"], body["ok"]) == (1, 1)
        made = await c.post("/console/api/hub/categories",
                            json={"id": "money", "title": "Деньги", "sort": 30})
        assert made.status_code == 200 and made.json()["categories"][1]["id"] == "money"
        bad = await c.post("/console/api/hub/categories", json={"id": "Bad!", "title": "x"})
        assert bad.status_code == 422
    async with client(console_app(), signed_in=False) as c:
        assert (await c.get("/console/api/hub/status")).status_code == 401


@pytest.mark.asyncio
async def test_personal_connector_switch_preserves_the_secret_and_refreshes_health(sqlite_db):
    uid = await save_upstream(UpstreamSpec("vera", "memory", url="http://mcp:8000/mcp",
                                         auth_kind="bearer"), secret=SECRET)
    await set_health(uid, "ok", tool_count=3)
    await set_health(uid, "down", "timeout: connection")
    [before] = await list_upstreams()
    url = "/console/api/vera/hub/upstream/enabled"
    body = {"project": "vera", "slug": "memory"}
    async with client(console_app()) as owner:
        assert (await owner.post(url, json={**body, "enabled": True})).status_code == 200
        [unchanged] = await list_upstreams()
        assert unchanged.health_at == before.health_at and unchanged.health_error == before.health_error
        assert unchanged.updated_at == before.updated_at

        assert (await owner.post(url, json={**body, "enabled": False})).status_code == 200
        [disabled] = await list_upstreams()
        assert (disabled.enabled, disabled.health, disabled.health_error, disabled.health_at) == (False, "unknown", "", None)
        assert disabled.secret_enc == before.secret_enc and disabled.last_ok_at == before.last_ok_at

        assert (await owner.post(url, json={**body, "enabled": True})).status_code == 200
        status = (await owner.get("/console/api/hub/status")).json()
        assert (status["total"], status["pending"], status["ok"]) == (1, 1, 0)
        assert (await owner.post(url, json={**body, "slug": "missing", "enabled": True})).status_code == 404


@pytest.mark.asyncio
async def test_hub_service_serves_the_same_status(sqlite_db):
    await save_category("memory", "Память", 10)
    await save_upstream(UpstreamSpec("vera", "memory", url="http://mcp:8000/mcp",
                                     category_id="memory"))
    app = build_app(background=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://hub") as c:
        body = (await c.get(STATUS_PATH)).json()
    assert body["total"] == 1 and body["categories"][0]["connectors"][0]["state"] == "pending"


@pytest.mark.asyncio
async def test_personal_hub_status_counts_only_its_visible_connectors(sqlite_db):
    await save_upstream(UpstreamSpec("itstep", "crm", url="https://crm.example/mcp", enabled=False))
    await save_upstream(UpstreamSpec("stepan", "stepan", url="https://stepan.example/mcp", enabled=False))
    uid = await save_upstream(UpstreamSpec("aib", "video", url="https://video.example/mcp"))
    await set_health(uid, "ok")
    await save_upstream(UpstreamSpec("vera", "calendar", url="http://calendar"))
    await save_upstream(UpstreamSpec("personal", "telegram", enabled=False))
    async with client(console_app()) as c:
        body = (await c.get("/console/api/hub/status")).json()
    assert (body["total"], body["connected"], body["ok"], body["pending"], body["down"], body["not_connected"]) == (
        3, 2, 1, 1, 0, 1)
    assert {v["id"] for g in body["categories"] for v in g["connectors"]} == {
        "aib/video", "vera/calendar", "personal/telegram"}
    app = build_app(background=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub") as c:
        assert (await c.get(STATUS_PATH)).json()["total"] == 5


@pytest.mark.asyncio
async def test_console_category_and_immediate_connector_check(sqlite_db, monkeypatch):
    fake = FakeUpstream(["read", "list"])
    reg = Registry(http=router({"fixture.example": fake}))
    app = build_app(registry=reg, background=False)
    async with client(console_app()) as owner:
        body = {"project": "vera", "slug": "memory", "url": "https://fixture.example/mcp",
                "category_id": "work"}
        path = "/console/api/vera/hub/upstream"
        assert (await owner.post(path, json=body)).status_code == 422
        cat = {"id": "work", "title": "Работа"}
        assert (await owner.post("/console/api/hub/categories", json=cat)).status_code == 200
        assert (await owner.post(path, json=body)).status_code == 200
        data = (await owner.get("/console/api/vera/hub/admin")).json()
        assert data["categories"] == [cat] and data["upstreams"][0]["category_id"] == "work"
        uid = data["upstreams"][0]["id"]
        transport = httpx.ASGITransport(app=app)
        factory = httpx.AsyncClient
        async with factory(transport=transport, base_url="http://hub") as hub:
            at = int(time.time()) - 100
            url = f"/internal/check/{uid}/{at}"
            assert (await hub.post(url, headers={"X-Hub-Check": check_signature(uid, at)})).status_code == 403
            assert (await hub.post(f"/internal/check/{uid}/{int(time.time())}")).status_code == 403
            assert not fake.requests
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=transport, **kw))
        key = {"project": "vera", "slug": "memory"}
        assert (await owner.post("/console/api/hub/check", json=key)).status_code == 200
        status = (await owner.get("/console/api/hub/status")).json()
        item = status["categories"][0]["connectors"][0]
        assert status["ok"] == 1 and item["tools"] == 2 and item["last_ok_at"]
        assert not fake.calls()
        await owner.post(path + "/enabled", json={**key, "enabled": False})
        assert (await owner.post("/console/api/hub/check", json=key)).status_code == 404
    await reg.close()
