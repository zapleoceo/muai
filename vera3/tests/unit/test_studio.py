"""Studio API inside the console app: real E9 and console_studio_items, a fake Broker."""
from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import studio_broker
from dashboard.console.studio_team import scheduler
from fastapi import HTTPException
from vera_shared import control
from vera_shared.office.agents import builder
from vera_shared.office.agents.draft import AgentDraft
from vera_shared.room.task_open import open_task
from vera_shared.room.task_take import claim
from vera_shared.room.task_wait import wait

pytestmark = pytest.mark.asyncio
ROOT = "/console/api/studio"
PATH = ROOT + "/agents/iris"
MODEL = {"id": "codex-sub/test", "billing_type": "subscription", "capabilities": ["chat:fast"],
         "owned_by": "codex-sub", "available": True, "evidence": "private"}
AGENT = {"name": "Ирис", "zone": "Аналитика", "model": MODEL["id"], "persona": "Сравнивай.",
         "expected_version": 0}
RUN = {"prompt": "Сравни 1 и 2", "version": 1, "priority": "batch",
       "request_id": "20000000-0000-4000-8000-000000000001"}
WRITES = [PATH, PATH + "/run", ROOT + "/jobs/1/cancel", ROOT + "/settings/monitor_fail_streak",
          ROOT + "/policy/iris", ROOT + "/plans/morning", ROOT + "/plans/morning/run",
          ROOT + "/plans/morning/pause", ROOT + "/runs/x1", ROOT + "/backfill", ROOT + "/tasks",
          ROOT + "/tasks/main/T/actions/pause", ROOT + "/tasks/main/T/answer",
          ROOT + "/guards/protected_branch", ROOT + "/guards/protected_branch/rollback"]


def _routes(routes):
    for route in routes:
        if hasattr(route, "original_router"):
            yield from _routes(route.original_router.routes)
        else:
            yield route


async def test_no_route_is_registered_twice():
    from dashboard.app import app
    seen = [(m, r.path) for r in _routes(app.routes) for m in getattr(r, "methods", None) or ["*"]]
    assert len(seen) == len(set(seen))
    assert ("POST", ROOT + "/plans/{key}/run") in seen


async def test_login_and_same_origin(sqlite_db):
    app = console_app()
    async with client(app, signed_in=False) as c:
        assert (await c.get(ROOT + "/agents")).status_code == 401
        assert (await c.get(ROOT + "/team")).status_code == 401
        for path in WRITES:
            assert (await c.post(path, json={})).status_code == 401, path
    async with client(app) as c:
        for path in WRITES:
            resp = await c.post(path, json={}, headers={"origin": "https://elsewhere.test"})
            assert resp.status_code == 403, path


async def test_drafts_and_versions(sqlite_db):
    await builder.save_agent_def(AgentDraft("foreign", "SIM", "test", "sim"),
                                 expected_version=0, changed_by="test", catalog=None)
    async with client(console_app()) as c:
        assert (await c.get(ROOT + "/agents")).json() == []
        assert (await c.post(PATH, json={**AGENT, "app": "sim"})).status_code == 422
        assert (await c.post(PATH, json={**AGENT, "zone": " "})).status_code == 422
        assert (await c.post(ROOT + "/agents/foreign", json=AGENT)).status_code == 409
        update = {**AGENT, "expected_version": 1, "zone": "Отчёты"}
        assert (await c.post(ROOT + "/agents/foreign", json=update)).status_code == 404
        assert (await c.get(ROOT + "/agents/foreign/history")).json() == []
        assert (await c.post(PATH, json=AGENT)).json()["version"] == 1
        assert (await c.post(PATH + "/run", json=RUN)).status_code == 422
        res = await c.post(PATH, json=update)
        assert res.json()["persona"] == "Зона ответственности: Отчёты\nСравнивай."
        assert (await c.post(PATH, json=update)).status_code == 409
        assert [a["version"] for a in (await c.get(PATH + "/history")).json()] == [2, 1]
        assert (await c.post(PATH + "/run", json=RUN)).status_code == 409


async def test_broker_scope(sqlite_db, monkeypatch):
    rows = [{**MODEL, "available": False}]
    own = {"job_id": 8, "labels": {"source": "vera-studio"}, "text": "ok", "key": "private"}
    other = {"job_id": 9, "labels": {"source": "other"}}

    async def broker(path, **kwargs):
        if path == "models":
            return {"data": rows}
        if path == "jobs" and "post" in kwargs:
            assert kwargs["post"]["no_shell"] is True and "tools" not in kwargs["post"]
            assert kwargs["post"]["labels"]["agent"] == "iris"
            assert kwargs["post"]["labels"]["registry_agent"] == "studio"
            assert "prompt_version" in kwargs["post"]["labels"]
            assert kwargs["key"].endswith(RUN["request_id"])
            return own
        if path == "usage":
            return {"total": {"calls": 5}, "limits": {}, "other": "private"}
        return {"jobs": {"jobs": [own, other]}, "jobs/8": own, "jobs/9": other,
                "jobs/8/cancel": {"state": "cancel_requested"}}[path]

    monkeypatch.setattr(studio_broker, "request", broker)
    async with client(console_app()) as c:
        active = {**AGENT, "active": True}
        assert (await c.post(PATH, json=active)).status_code == 422
        rows[0] = MODEL
        assert (await c.post(PATH, json=active)).json()["active"]
        # the account's list lost the model: the saved agent still runs, the choosers see the flag
        rows[0] = {**MODEL, "offered": False}
        shown = (await c.get(ROOT + "/models")).json()[0]
        assert (shown["eligible"], shown["offered"]) == (True, False)
        assert (await c.post(PATH + "/run", json=RUN)).json() == {"job_id": 8}
        assert (await c.post(PATH + "/run", json=RUN)).json() == {"job_id": 8}
        for view in ("models", "usage", "jobs", "jobs/8"):
            assert "private" not in (await c.get(ROOT + "/" + view)).text
        assert len((await c.get(ROOT + "/jobs")).json()["jobs"]) == 1
        assert (await c.get(ROOT + "/jobs/9")).status_code == 404
        assert (await c.post(ROOT + "/jobs/9/cancel")).status_code == 404
        assert (await c.post(ROOT + "/jobs/8/cancel")).json()["state"] == "cancel_requested"


async def test_settings_and_team_flag(sqlite_db, monkeypatch):
    setter = AsyncMock()
    monkeypatch.setattr(control, "get_settings_values",
                        AsyncMock(return_value={s.key: s.default for s in control.SETTINGS}))
    monkeypatch.setattr(control, "set_control", setter)
    monkeypatch.delenv(scheduler.FLAG, raising=False)
    async with client(console_app()) as c:
        assert len((await c.get(ROOT + "/settings")).json()) == 9
        for key in ("unknown", "monitor_backlog_enabled"):
            assert (await c.post(ROOT + "/settings/" + key, json={"value": 2})).status_code == 422
        assert (await c.post(ROOT + "/settings/monitor_fail_streak", json={"value": 3})).status_code == 200
        assert (await c.get(ROOT + "/team")).json()["scheduler_enabled"] is False
        monkeypatch.setenv(scheduler.FLAG, "1")
        assert (await c.get(ROOT + "/team")).json()["scheduler_enabled"] is True
    setter.assert_awaited_once_with("monitor_fail_streak", "3")


async def test_broker_network(monkeypatch):
    monkeypatch.setenv("BROKER_URL", "https://example.invalid")
    monkeypatch.setenv("BROKER_PROJECT_KEY", "private")
    response = httpx.Response(403, request=httpx.Request("GET", "https://example.invalid"), text="private")
    monkeypatch.setattr(httpx.AsyncClient, "request", AsyncMock(return_value=response))
    with pytest.raises(HTTPException) as caught:
        await studio_broker.models()
    assert caught.value.status_code == 502 and "private" not in caught.value.detail


async def test_console_broker_range_and_metadata(sqlite_db, monkeypatch):
    row = {"job_id": 7, "labels": {"source": "vera-studio", "account": "private"},
           "tokens_out": 16, "provider": "atlas", "model": "fast", "retry_count": 2,
           "key_label": "private", "account_id": "private", "evidence": "private",
           "error": "private", "trace_id": "private", "idempotency_key": "private"}
    data = {"total": {"cache_hit_ratio": 0.25}, "limits": {}, "by_workflow": [
        {"workflow": "studio", "cache_read_tokens": 12, "key": "private"}]}

    async def broker(path, **kwargs):
        if path == "usage":
            if kwargs:
                assert kwargs == {"from": "2026-11-01", "to": "2026-12-01"}
            return data
        if path == "jobs":
            assert kwargs == {"status": "error", "cursor": "abc_1", "limit": "40", "label.source": "vera-studio"}
            return {"jobs": [row, {**row, "labels": {"source": "other"}}], "next_cursor": "abc_2"}
        if path == "models":
            return {"data": [{**MODEL, "price": {"input_usd_per_mtok": 1.5, "key": "private"}},
                             {"id": "vivix/vivix-w1", "video_queue_eligible": True, "video_queue_active": False,
                              "capabilities": ["video"], "output_modalities": ["video"], "key": "private"}]}
        assert path == "jobs/7"
        return row

    monkeypatch.setattr(studio_broker, "request", broker)
    assert "by_workflow" not in await studio_broker.usage()
    async with client(console_app()) as c:
        for path in ("usage?start=2026-01-01", "usage?start=2026-01-01&end=2028-01-01",
                     "jobs?cursor=bad!", "jobs?status=other"):
            assert (await c.get(ROOT + "/" + path)).status_code == 422
        usage = (await c.get(ROOT + "/usage?start=2026-11-01&end=2026-12-01")).json()
        assert usage["by_workflow"] == [{"workflow": "studio", "cache_read_tokens": 12}]
        assert usage["total"]["cache_hit_ratio"] == 0.25
        jobs = (await c.get(ROOT + "/jobs?status=error&cursor=abc_1")).json()
        assert len(jobs["jobs"]) == 1 and jobs["next_cursor"] == "abc_2"
        assert jobs["jobs"][0]["retry_count"] == 2
        model, vivix = (await c.get(ROOT + "/models")).json()
        assert vivix["video_queue_eligible"] is True and vivix["video_queue_active"] is False
        assert vivix["output_modalities"] == ["video"] and "key" not in vivix
        assert model["price"] == {"input_usd_per_mtok": 1.5} and model["eligible"]
        detail = (await c.get(ROOT + "/jobs/7")).json()
        assert detail["tokens_out"] == 16 and detail["provider"] == "atlas"
        assert "private" not in str([jobs, detail, model, usage])
        data["by_workflow"] = [None]
        assert (await c.get(ROOT + "/usage")).status_code == 502


async def test_pool_totals_only(sqlite_db, monkeypatch):
    data = {"providers": [{"provider": "any", "alive": 3, "dead": 2, "cooldown": 1, "total": 6}]}
    monkeypatch.setattr(studio_broker, "request", AsyncMock(return_value=data))
    async with client(console_app()) as c:
        assert (await c.get(ROOT + "/pool")).json() == {"alive": 3, "dead": 2, "cooldown": 1, "total": 6}


async def test_office_tasks_idempotency(sqlite_db):
    draft = {"title": "Задача", "client_id": "a" * 32, "project": "Vera", "priority": 2,
             "goal": "Проверить результат"}
    async with client(console_app()) as c:
        resp = await c.post(ROOT + "/tasks", json=draft)
        assert resp.json()["created"]
        assert not (await c.post(ROOT + "/tasks", json=draft)).json()["created"]
        assert (await c.post(ROOT + "/tasks", json={**draft, "title": "Другая"})).status_code == 409
        task = ROOT + "/tasks/main/" + resp.json()["task_id"]
        assert (await c.get(task)).json()["item"]["next_step"] == draft["goal"]
        assert (await c.post(task + "/actions/pause", json={"reason": "Тест"})).status_code == 200
        assert (await c.post(ROOT + "/tasks/main/no/actions/pause",
                             json={"reason": "Тест"})).status_code == 404


@pytest.mark.parametrize("project", ["SIM", "Veranda", "SnifferBot", "custom.Project_7-x", "a" * 64])
async def test_studio_tasks_accept_any_room_project(sqlite_db, project):
    draft = {"title": "Задача", "client_id": "b" * 32, "project": project, "goal": "Проверить результат"}
    async with client(console_app()) as c:
        result = await c.post(ROOT + "/tasks", json=draft)
        assert result.status_code == 200 and result.json()["created"]
        task = "/tasks/main/" + result.json()["task_id"]
        for base, action in ((ROOT, "pause"), ("/console/api", "resume")):
            card = (await c.get(base + task)).json()
            assert card["item"]["project"] == project
            assert action in card["actions"]
            assert (await c.post(base + task + "/actions/" + action, json={"reason": "Тест"})).status_code == 200


async def test_studio_rejects_invalid_room_project_before_intake(sqlite_db):
    draft = {"title": "Задача", "client_id": "c" * 32, "goal": "Проверить результат"}
    async with client(console_app()) as c:
        for project in ("", " ", "a/b", "x" * 65):
            assert (await c.post(ROOT + "/tasks", json={**draft, "project": project})).status_code == 422
        assert (await c.post(ROOT + "/tasks", json={**draft, "project": "New_Project"})).json()["created"]


@pytest.mark.parametrize("base", ["/console/api", ROOT])
async def test_owner_cancels_waiting_connected_card_only_once(sqlite_db, base):
    key = {"room": "main", "task_id": "dm-Sentinel-test"}
    await open_task(**key, title="Фото", project="SIM", agent="test", paths=None)
    lease = await claim(**key, agent="test", lease_seconds=600)
    await wait(**key, agent="test", fencing_token=lease["fencing_token"], until_seconds=3600, reason="Фото")
    path = base + "/tasks/main/dm-Sentinel-test"
    url = path + "/actions/cancel"
    body = {"reason": "не нужно уже"}
    app = console_app()
    async with client(app, signed_in=False) as guest:
        assert (await guest.post(url, json=body)).status_code == 401
    async with client(app) as c:
        assert (await c.post(url, json=body, headers={"origin": "https://elsewhere.test"})).status_code == 403
        assert (await c.post(url, json={"reason": "x" * 200_001})).status_code == 422
        assert {"pause", "wait_resolve", "cancel"} <= set((await c.get(path)).json()["actions"])
        assert (await c.post(url, json=body)).status_code == 200
        assert (await c.post(url, json=body)).status_code == 200
        card = (await c.get(path)).json()
        assert not card["actions"] and not card["item"]["holder"]
        assert [e["kind"] for e in card["events"]].count("cancelled") == 1
        assert (await c.post(base + "/tasks/main/missing/actions/cancel", json=body)).status_code == 404


async def test_protected_guards_on_both_url_groups(sqlite_db):
    body = {"mode": "off", "reason": "Тест", "expected_version": 1}
    async with client(console_app()) as c:
        before = (await c.get("/console/api/guards")).json()
        for base in ("/console/api/guards/", ROOT + "/guards/"):
            assert (await c.post(base + "sim_live_call_deploy", json=body)).status_code == 403
            rollback = {"to_version": 1, "reason": "Тест", "expected_version": 1}
            assert (await c.post(base + "sim_live_call_deploy/rollback", json=rollback)).status_code == 403
        assert (await c.get("/console/api/guards")).json()["items"] == before["items"]
        base = ROOT + "/guards/"
        assert (await c.post(base + "protected_branch", json=body)).status_code == 200
        assert (await c.post(base + "protected_branch", json=body)).status_code == 409
        rollback = {"to_version": 1, "reason": "Тест", "expected_version": 2}
        assert (await c.post(base + "protected_branch/rollback", json=rollback)).status_code == 200


@pytest.mark.parametrize("size", [30_000, 200_000])
async def test_long_studio_text_survives_validation_and_storage(sqlite_db, size):
    from dashboard.console.studio_team import plans

    text = "я" * size
    step = plans.Step(agent="iris", prompt=text)
    policy = plans.Policy(rev=0, role="Редактор", department="Новости", sources=[], peers=[], rules=text)
    plan = plans.Plan(rev=0, title=text, steps=[step], trigger="manual", enabled=False)
    assert policy.rules == step.prompt == plan.title == text
    async with client(console_app()) as c:
        response = await c.post(PATH, json={**AGENT, "zone": None, "persona": text})
        assert response.status_code == 200, response.text
        assert response.json()["persona"] == text
        assert (await builder.get_agent_view("iris"))["persona"] == text


async def test_torrent_studio_run_pins_subscription(sqlite_db, monkeypatch):
    from dashboard.console.studio_team import torrent, torrent_batch

    model = {**MODEL, "owned_by": "opencode-sub", "id": "opencode-sub/fixture"}
    request = AsyncMock(side_effect=[{"data": [model]}, {"data": [model]}, {"job_id": 37}])
    monkeypatch.setattr(studio_broker, "request", request)
    read = AsyncMock(return_value={"isError": False, "content": [
        {"text": '{"results":[],"sources":[{"source":"index","status":"empty"}]}'},
    ]})
    monkeypatch.setattr(torrent_batch.agent_tools, "call_tool", read)
    path = ROOT + "/agents/" + torrent.PROFILE
    async with client(console_app()) as c:
        saved = await c.post(path, json={**AGENT, "active": True, "model": model["id"]})
        assert saved.status_code == 200
        result = await c.post(path + "/run", json={**RUN, "prompt": "Ubuntu 24.04.5 server amd64"})
        assert result.json() == {"job_id": 37}
    read.assert_awaited_once_with("persona:" + torrent.PROFILE, torrent.TOOL,
                                  {"query": "Ubuntu 24.04.5 server amd64"})
    payload = request.await_args.kwargs["post"]
    assert payload["subscription_models"] == [model["id"]]
    assert payload["key_tier"] == "subscription" and payload["no_shell"]
    assert '"schema_version": 2' in payload["messages"][-1]["content"]
    assert '"status": "not_found"' in payload["messages"][-1]["content"]
    assert any(
        message["role"] == "system" and torrent_batch.INSTRUCTION in message["content"]
        for message in payload["messages"]
    )
