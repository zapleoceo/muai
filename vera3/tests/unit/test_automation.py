"""Единый центр автоматизации: перечень, пауза, правка, проба и журнал на настоящих движках отдела и Студии."""
from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from console_kit import client, console_app
from dashboard.console import automation, studio_broker
from dashboard.console.department import routing, store, worker
from dashboard.console.studio_team import plans, scheduler
from dashboard.console.studio_team import state as st
from studio_kit import FakeBroker, install_staff, patch_broker, policy
from vera_shared import media_requeue
from vera_shared.control import set_control
from vera_shared.inbox import live_dispatcher
from vera_shared.office.agents import builder
from vera_shared.office.agents.draft import AgentDraft
from vera_shared.office.ports.model_gateway import ModelInfo
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
BASE = "/console/api/automation"
DUTY = {"title": "Утренний отчёт", "prompt": "Сделай отчёт", "priority": 100, "rev": 0, "source": "schedule",
        "kind": "daily", "time": "09:00", "enabled": True, "agent": "staff-iris", "match": {}}
EVENT_DUTY = {**DUTY, "title": "Блокеры", "source": "office", "kind": "blocked", "time": None}
PLAN = {"rev": 0, "title": "План", "steps": [{"agent": "staff-iris", "prompt": "Отчёт", "review": False}],
        "trigger": "daily", "weekday": 0, "time": "10:00", "enabled": True, "priority": "batch"}


async def settle():
    """Несколько тиков исполнителя: отправка, опрос Брокера, итог."""
    for _ in range(4):
        await worker.tick(schedule=False)


@pytest_asyncio.fixture
async def broker(sqlite_db, monkeypatch):
    monkeypatch.setenv("CONSOLE_STUDIO_SCHEDULER", "1")
    await install_staff()
    fake = FakeBroker()
    patch_broker(monkeypatch, fake)

    async def result(job, *, cancel=False):
        return {"agent": fake.calls[job - 1][0]["agent_def_id"], "status": "done",
                "text": json.dumps({"answer": "Готово"}, ensure_ascii=False)}
    monkeypatch.setattr(studio_broker, "job_detail", result)
    return fake


def rule(data, rid):
    return next(r for r in data["rules"] if r["id"] == rid)


async def test_owner_only(sqlite_db):
    app = console_app()
    async with client(app, signed_in=False) as c:
        assert (await c.get(BASE)).status_code == 401
        assert (await c.get(BASE + "/journal")).status_code == 401
    async with client(app) as c:
        foreign = {"origin": "https://elsewhere.test"}
        for path in ("rules/duty/x", "rules/duty/x/enabled", "rules/plan/x/enabled", "rules/duty/x/test"):
            assert (await c.post(f"{BASE}/{path}", json={}, headers=foreign)).status_code == 403


async def test_registry_lists_every_kind_and_marks_read_only(broker):
    async with client(console_app()) as c:
        assert (await c.post(f"{BASE}/rules/duty/morning", json=DUTY)).is_success
        assert (await c.post(f"{BASE}/rules/duty/blockers", json=EVENT_DUTY)).is_success
        assert (await c.post("/console/api/studio/plans/daily", json=PLAN)).is_success
        data = (await c.get(BASE)).json()
    timed, event, plan = rule(data, "duty:morning"), rule(data, "duty:blockers"), rule(data, "plan:daily")
    assert (timed["kind"], timed["schedule"]["kind"], timed["state"]) == ("time", "daily", "on")
    assert (event["kind"], event["event"]["source"], event["next"]) == ("event", "office", None)
    assert plan["origin"] == "plan" and plan["editable"] is False and plan["can_toggle"]
    origins = {r["origin"] for r in data["rules"]}
    assert {"duty", "plan", "loop", "service", "external"} <= origins
    for r in data["rules"]:
        if r["origin"] in ("loop", "service", "external"):
            assert not (r["can_toggle"] or r["can_test"] or r["editable"]), r["id"]
    assert rule(data, "loop:room-watchdog")["schedule"]["seconds"] == 60
    assert rule(data, "service:triage-poll")["schedule"]["seconds"] == 5
    assert rule(data, "service:media-poll")["schedule"]["seconds"] == 3
    assert rule(data, "service:office-closure-notices")["enabled"] is None
    assert not [r for r in data["rules"] if r["id"] == "service:mcp-code-review"]
    assert rule(data, "service:voice-worker")["last"] is None
    catalog = rule(data, "service:broker-catalog")
    assert catalog["schedule"]["seconds"] == 86400 and "03:00" in catalog["note"]
    assert rule(data, "external:duet-wake")["enabled"] is False
    counts = data["counts"]
    assert counts["on"] >= 3 and counts["paused"] >= 1 and counts["time"] >= 2 and counts["event"] >= 2
    assert counts["on"] + counts["paused"] <= counts["all"] and counts["time"] + counts["event"] == counts["all"]


async def test_finance_service_loops_stay_in_the_registry_without_the_financier(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_SYNC", "service")
    monkeypatch.setenv("FINANCIER", "on")
    async with client(console_app()) as c:
        rules = (await c.get(BASE)).json()["rules"]
    assert all(row["id"] != "loop:financier" for row in rules)  # проходы Финансиста ведёт роль движка
    for name in ("finance-bybit", "finance-bybit-ledger", "finance-mono", "finance-fx", "finance-poster", "finance-letters"):
        found, = (row for row in rules if row["id"] == f"loop:{name}")
        assert "vera3-finance" in found["source"]
        assert found["enabled"] is None and not found["can_toggle"]


async def test_media_upkeep_shows_persisted_receipt_without_controls(broker):
    key = "service:media-upkeep"
    async with client(console_app()) as c:
        initial = rule((await c.get(BASE)).json(), key)
        assert initial["enabled"] is None and not initial["can_test"] and not initial["can_toggle"]
        assert initial["last"] is None and initial["next"] is None

        finished = datetime.now(UTC) - timedelta(hours=1)
        await set_control(media_requeue.LAST_RUN_KEY, finished.replace(tzinfo=None).isoformat())
        observed = rule((await c.get(BASE)).json(), key)
        assert observed["last"] == {"at": finished.isoformat(), "state": "done"}
        assert observed["next"] == (finished + media_requeue.EVERY).isoformat()
        lines = (await c.get(BASE + "/journal")).json()["lines"]
        assert [(line["rule"], line["at"], line["state"], line["source"]) for line in lines] == [
            (key, finished.isoformat(), "done", "service"),
        ]

        await set_control(media_requeue.LAST_RUN_KEY, "unavailable")
        assert rule((await c.get(BASE)).json(), key)["last"] is None
        assert (await c.get(BASE + "/journal")).json()["lines"] == []


async def test_registry_reports_dispatcher_result_separately_from_pulse(broker, monkeypatch):
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    now = utc_naive_now()
    result_at = now - timedelta(minutes=5)
    runtime = {"mode": "live", "status": "ok", "control_version": live_dispatcher.CONTROL_VERSION,
               "checked_at": now.isoformat(), "last_result_at": result_at.isoformat()}
    await st.put(live_dispatcher.KIND, live_dispatcher.KEY, runtime)
    await st.put("inbox", "config", {"enabled": True, "checked": now.isoformat()})

    async with client(console_app()) as c:
        actual = rule((await c.get(BASE)).json(), "service:inbox-dispatcher")
        assert actual["kind"] == "event" and not actual["can_toggle"]
        assert actual["last"]["at"] == result_at.replace(tzinfo=UTC).isoformat()
        assert actual["note"] == "Рабочий сигнал серверного диспетчера подтверждён."

        error = {**runtime, "status": "error", "error": "internal-error-detail"}
        await st.put(live_dispatcher.KIND, live_dispatcher.KEY, error)
        failed = rule((await c.get(BASE)).json(), "service:inbox-dispatcher")
        assert failed["last"] == actual["last"]
        assert failed["runtime_status"] == "failed"
        assert failed["note"] == "Серверный диспетчер сообщил об ошибке. Входящие разбирает Пульт."
        assert "internal-error-detail" not in str(failed)

        stale = (now - timedelta(seconds=live_dispatcher.FRESH_SECONDS + 1)).isoformat()
        await st.put(live_dispatcher.KIND, live_dispatcher.KEY, {**error, "checked_at": stale})
        fallback = rule((await c.get(BASE)).json(), "service:inbox-dispatcher")
        assert fallback["last"] == actual["last"]
        assert fallback["runtime_status"] is None
        assert fallback["note"] == "Нет свежего сигнала сервера. Входящие разбирает Пульт."

        await st.put(live_dispatcher.KIND, live_dispatcher.KEY, runtime)
        changed = utc_naive_now().isoformat()
        await st.put(live_dispatcher.CONTROL_KIND, live_dispatcher.KEY, {"mode": "paused", "changed_at": changed})
        pending = rule((await c.get(BASE)).json(), "service:inbox-dispatcher")
        assert pending["note"] == "Владелец запросил паузу. Подтверждения от сервера нет."

        await st.put(live_dispatcher.KIND, live_dispatcher.KEY,
                     {**runtime, "checked_at": utc_naive_now().isoformat(), "status": "paused"})
        paused = rule((await c.get(BASE)).json(), "service:inbox-dispatcher")
        assert paused["note"] == "Серверный диспетчер приостановлен владельцем."


async def test_pause_keeps_rights_and_resume_keeps_schedule(broker):
    async with client(console_app()) as c:
        weekly = {**DUTY, "kind": "weekly", "weekday": 2, "time": "08:15", "audience": "dot", "priority": 7}
        saved = (await c.post(f"{BASE}/rules/duty/weekly", json=weekly)).json()
        assert datetime.fromisoformat(saved["next"]).astimezone(st.TZ).weekday() == 2
        paused = await c.post(f"{BASE}/rules/duty/weekly/enabled", json={"enabled": False, "rev": saved["rev"]})
        assert paused.json()["enabled"] is False
        assert (await c.post(f"{BASE}/rules/duty/weekly/enabled",
                             json={"enabled": True, "rev": saved["rev"]})).status_code == 409
        back = (await c.post(f"{BASE}/rules/duty/weekly/enabled",
                             json={"enabled": True, "rev": paused.json()["rev"]})).json()
        for field in ("kind", "weekday", "time", "audience", "priority", "agent", "prompt", "title"):
            assert back[field] == weekly[field], field
        assert back["next"] == saved["next"]
        bad = {**DUTY, "kind": "weekly", "weekday": None}
        assert (await c.post(f"{BASE}/rules/duty/bad", json=bad)).status_code == 422
        assert (await c.post(f"{BASE}/rules/duty/bad", json={**DUTY, "kind": "cron"})).status_code == 422


@pytest.mark.parametrize("timing", [
    {"kind": "hourly", "time": "00:30"},
    {"kind": "cron", "cron": "30 8 * * 1-5", "tz": "Asia/Kathmandu"},
])
async def test_timer_fires_once_after_repeat_and_shows_in_registry_and_journal(broker, timing):
    fake = broker
    async with client(console_app()) as c:
        saved = (await c.post(f"{BASE}/rules/duty/tick", json={**DUTY, **timing})).json()
        before = (datetime.now(UTC) - timedelta(minutes=2)).isoformat()
        await st.put(routing.DUTY, "tick", {**saved, "next": before})
        await scheduler.tick(schedule=True)
        await scheduler.tick(schedule=True)  # повтор тика и перезапуск: тот же интервал не запускается дважды
        await settle()
        assert len(fake.calls) == 1 and len(await store.rows()) == 1
        data = (await c.get(BASE)).json()
        assert rule(data, "duty:tick")["last"]["state"] == "done"
        assert rule(data, "duty:tick")["next"] > before
        lines = (await c.get(BASE + "/journal")).json()["lines"]
        assert [(x["rule"], x["state"], x["source"]) for x in lines] == [("duty:tick", "done", "schedule")]


async def test_due_rules_skip_removed_rows_and_admit_remaining_slots_once(broker, monkeypatch):
    async with client(console_app()) as c:
        duty = (await c.post(f"{BASE}/rules/duty/surviving", json=DUTY)).json()
        plan = (await c.post("/console/api/studio/plans/surviving", json=PLAN)).json()

    now = st.clock()
    await st.put(routing.DUTY, "surviving", {**duty, "next": now})
    await st.put("plan", "surviving", {**plan, "enabled": True, "next": now})
    load_rows = st.rows

    async def inventory(kind, *args, **kwargs):
        rows = await load_rows(kind, *args, **kwargs)
        if kind == "plan" or kind == routing.DUTY:
            return [{"id": "removed", "enabled": True, "source": "schedule", "next": now}, *rows]
        return rows

    monkeypatch.setattr(st, "rows", inventory)
    await scheduler.due()
    await routing.due(st.clock())
    await scheduler.due()
    await routing.due(st.clock())
    assert [row["plan"] for row in await st.rows("run")] == ["surviving"]
    assert [row["duty"] for row in await store.rows()] == ["surviving"]
    assert broker.calls == []


@pytest.mark.parametrize("timing", [
    {"kind": "interval", "interval_minutes": 1},
    {"kind": "cron", "cron": "15 9 * * MON-FRI"},
])
async def test_new_timing_round_trips_in_duties_and_plans(broker, timing):
    common = {"tz": "Asia/Kathmandu", "time": None}
    async with client(console_app()) as c:
        duty = {**DUTY, **common, **timing}
        plan = {**PLAN, **common, **{k: v for k, v in timing.items() if k != "kind"}, "trigger": timing["kind"]}
        for origin, path, payload in (("duty", f"{BASE}/rules/duty/new", duty),
                                      ("plan", "/console/api/studio/plans/new", plan)):
            saved = (await c.post(path, json=payload)).json()
            switch = f"{BASE}/rules/{origin}/new/enabled"
            paused = (await c.post(switch, json={"enabled": False, "rev": saved["rev"]})).json()
            assert paused["next"] is None
            resumed = (await c.post(switch, json={"enabled": True, "rev": paused["rev"]})).json()
            assert datetime.fromisoformat(resumed["next"]).utcoffset() == timedelta(0)
            shown = rule((await c.get(BASE)).json(), f"{origin}:new")["schedule"]
            assert all(shown[k] == v for k, v in (timing | common).items())

        assert (await c.post(f"{BASE}/rules/duty/new", json={**duty, "tz": "UTC+25"})).status_code == 422
        impossible = {**DUTY, "kind": "cron", "cron": "0 0 31 2 *", "enabled": False}
        assert (await c.post(f"{BASE}/rules/duty/bad", json=impossible)).status_code == 422


async def test_paused_event_rule_does_not_route_and_resume_does(broker):
    async with client(console_app()) as c:
        saved = (await c.post(f"{BASE}/rules/duty/blockers", json=EVENT_DUTY)).json()
        paused = (await c.post(f"{BASE}/rules/duty/blockers/enabled",
                               json={"enabled": False, "rev": saved["rev"]})).json()
        event = {"source": "office", "kind": "blocked", "external_id": "e1", "payload": {}}
        first = (await c.post("/console/api/department/events", json=event)).json()
        assert first["state"] == "unmatched"
        await c.post(f"{BASE}/rules/duty/blockers/enabled", json={"enabled": True, "rev": paused["rev"]})
        again = (await c.post(f"/console/api/department/events/{first['id']}/retry")).json()
        assert again["state"] == "queued" and again["agent"] == "staff-iris"


async def test_manual_probe_leaves_one_receipt_and_is_idempotent(broker):
    fake = broker
    async with client(console_app()) as c:
        await c.post(f"{BASE}/rules/duty/blockers", json={**EVENT_DUTY, "enabled": False})
        request = str(uuid.uuid4())
        first = (await c.post(f"{BASE}/rules/duty/blockers/test", json={"request_id": request})).json()
        second = (await c.post(f"{BASE}/rules/duty/blockers/test", json={"request_id": request})).json()
        assert first["id"] == second["id"] and first["state"] == "queued"
        await settle()
        assert len(fake.calls) == 1  # пауза не мешает пробе, повтор запроса не запускает вторую
        lines = (await c.get(BASE + "/journal")).json()["lines"]
        assert [(x["rule"], x["state"], x["source"], x["kind"]) for x in lines] == [
            ("duty:blockers", "done", "owner", "test")]
        data = (await c.get(BASE)).json()
        assert rule(data, "duty:blockers")["enabled"] is False
        assert (await c.post(f"{BASE}/rules/duty/missing/test", json={"request_id": request})).status_code == 404


async def test_last_runs_read_no_texts_and_cover_probes(broker):
    at = "2026-12-30T10:00:00+00:00"
    base = {"kind": "daily", "agent": None, "state": "done", "priority": "batch", "digest": "d", "actions": [],
            "created": at, "trace": [{"at": at, "stage": "done", "message": "m"}], "answer": "text"}
    await store.save({**base, "id": "a", "source": "schedule", "external_id": "a", "duty": "tick", "data": {},
                      "started_at": "2026-12-30T11:00:00+00:00", "at": at})
    await store.save({**base, "id": "b", "source": "owner", "kind": "test", "external_id": "b", "duty": None,
                      "data": {"payload": {"duty": "probe"}}, "at": at})
    assert await automation._last_runs() == {
        "duty:tick": {"at": "2026-12-30T11:00:00+00:00", "state": "done", "trigger": "schedule"},
        "duty:probe": {"at": at, "state": "done", "trigger": "owner"}}
    assert not {"trace", "answer"} & set((await store.starts(5))[0])


async def test_plan_pause_resume_and_probe(broker):
    async with client(console_app()) as c:
        saved = (await c.post("/console/api/studio/plans/daily", json=PLAN)).json()
        paused = (await c.post(f"{BASE}/rules/plan/daily/enabled", json={"enabled": False, "rev": saved["rev"]})).json()
        assert paused["enabled"] is False and paused["next"] is None
        resumed = (await c.post(f"{BASE}/rules/plan/daily/enabled", json={"enabled": True, "rev": paused["rev"]})).json()
        assert resumed["enabled"] and resumed["time"] == "10:00" and resumed["next"]
        assert resumed["steps"] == paused["steps"] == saved["steps"]
        probe = (await c.post(f"{BASE}/rules/plan/daily/test", json={"request_id": str(uuid.uuid4())})).json()
        assert probe["journal"] == "run" and probe["state"] == "queued"
        lines = (await c.get(BASE + "/journal")).json()["lines"]
        assert [(x["rule"], x["source"]) for x in lines] == [("plan:daily", "test")]
        manual = {**PLAN, "trigger": "manual", "enabled": False}
        await c.post("/console/api/studio/plans/hand", json=manual)
        assert "plan:hand" not in {r["id"] for r in (await c.get(BASE)).json()["rules"]}


async def test_plan_resumes_after_an_agent_change_without_resave(broker):
    agent = await plans.current(PLAN["steps"][0]["agent"])
    async with client(console_app()) as c:
        paused = (await c.post("/console/api/studio/plans/daily", json={**PLAN, "enabled": False})).json()
        model = "codex-sub/updated"
        draft = AgentDraft(agent["agent_def_id"], agent["name"], model, "vera", persona=agent["persona"], active=True)
        await builder.save_agent_def(draft, expected_version=agent["version"], changed_by="test",
                                     catalog=(ModelInfo(model, True, ("interactive", "batch")),))
        response = await c.post(f"{BASE}/rules/plan/daily/enabled", json={"enabled": True, "rev": paused["rev"]})
        assert response.is_success and response.json()["enabled"]


async def test_plan_resumes_after_policy_change_without_resave(broker):
    agent_id = PLAN["steps"][0]["agent"]
    path = "/console/api/studio/plans/daily"
    async with client(console_app()) as c:
        paused = (await c.post(path, json={**PLAN, "enabled": False})).json()
        await plans.save_policy(agent_id, await policy(agent_id, rules="Новая редакция"), await plans.roster())

        response = await c.post(f"{BASE}/rules/plan/daily/enabled", json={"enabled": True, "rev": paused["rev"]})
        assert response.status_code == 200
        resumed = response.json()
        assert resumed["enabled"] and resumed["next"]
        assert resumed["rev"] == paused["rev"] + 1
        assert resumed["steps"] == paused["steps"]
        assert await st.require("plan", "daily") == resumed
        assert broker.calls == []

        await st.put("plan", "daily", {**resumed, "next": (
            datetime.now(UTC) - timedelta(minutes=1)).isoformat()})
        for _ in range(2):
            await scheduler.tick(schedule=True)
        [run] = await st.rows("run")
        assert run["state"] == "done" and run["jobs"] == [1]
        assert len(broker.calls) == 1 and "Новая редакция" in broker.calls[0][0]["persona"]
        current = await st.require("plan", "daily")
        assert current["enabled"] and current["rev"] == resumed["rev"]
        assert current["steps"] == paused["steps"]
