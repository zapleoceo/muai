"""PM cost and review boundaries across initial selection, retry and claim."""
import json
from datetime import timedelta

import pytest
from dashboard.console import office_pm as pm
from dashboard.console import pm_brief
from dashboard.console.studio_team import state as st
from office_pm_helpers import quota, subscription
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_routing import here
from test_office_pm import retry
from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_models
from vera_shared.room.task_lifecycle import claim
from vera_shared.timeutil import utc_naive_now

TERRA = "codex-sub/gpt-6.1-terra"
ASTRA = "gpt-6.3-astra"
SOL = "gpt-6.2-sol"
SONNET = "claude-sonnet-5-5"
SIMPLE = {**dict.fromkeys(pm_brief.FIELDS, "Проверить иконку"), "complexity": "simple",
          "model": "terra", "qa_required": False, "decision_reason": "Только цвет иконки"}


def _profile(session, model, principal="dot", age=0):
    return Instance(instance_id=session, principal=principal, epoch=1, label="Acer_Other",
                    secret_sha256="0" * 64, client_info={"session": session, "executor_model": model},
                    last_seen_at=utc_naive_now() - timedelta(minutes=age))


@pytest.mark.parametrize("scope", ["архитектура", "изменение прав", "права доступа", "оплата", "обновление БД",
                                   "миграция", "изменить логику", "неоднозначная схема", "платёж"])
def test_risk_never_bypasses_qa(scope):
    result = pm_brief.decision({"trusted": True, "title": "иконка", "goal": scope}, SIMPLE)
    assert result["complexity"] == "complex" and result["qa_required"]
    assert result["models"] == ["astra", "opus"]


def test_ordinary_and_ambiguous():
    row = {"trusted": True, "title": "Пульт", "goal": "добавить поле"}
    normal = pm_brief.decision(row, dict(SIMPLE, complexity="standard", model="sol"))
    assert not normal["qa_required"] and normal["models"] == ["sol", "sonnet"]
    review = dict(SIMPLE, complexity="standard", model="sol", qa_required=True,
                  decision_reason="Нужна проверка нескольких связанных сценариев")
    assert pm_brief.decision(row, review)["qa_required"]
    assert pm_brief.decision(row, dict(SIMPLE, model="unknown"))["complexity"] == "complex"
    assert pm_brief.decision(row, SIMPLE)["qa_required"]
    assert not pm_brief.decision(dict(row, trusted=False), SIMPLE)["qa_required"]
    assert pm_models.family("sonnet") is None
    assert pm_models.family("claude-sonnet-5-5-opus") is None


@pytest.mark.asyncio
async def test_recommended_astra_waits_for_astra_and_never_goes_to_sol(sqlite_db, monkeypatch):
    broker = subscription(monkeypatch, registered=False)
    recommendation = dict(SIMPLE, complexity="complex", model="astra", qa_required=True)
    broker.return_value = json.dumps(recommendation), {}
    key = await pm.enqueue(task_id="test-urgent", project="Vera", title="Пульт",
                           goal="Поменять цвет иконки", trusted=True, priority=0)
    assert await pm.tick()
    wait = await st.require(pm.KIND, key)
    assert wait["state"] == "retry" and pm_models.waiting() in wait["reason"]
    assert wait["reason"].startswith("Ожидает исполнителя") and "Astra / Opus" in wait["reason"]
    await add(sqlite_db, here("Acer_Panel"), _profile("Acer_Panel", SOL))
    await add(sqlite_db, quota("Acer_Panel"))
    await retry(key)
    assert (await st.require(pm.KIND, key))["state"] == "retry"  # Sol is not enough for a complex card
    async with sqlite_db() as db:
        profile = await db.get(Instance, "Acer_Panel")
        profile.client_info = {**profile.client_info, "executor_model": ASTRA}
    await retry(key)
    ready = await st.require(pm.KIND, key)
    assert ready["state"] == "ready" and ready["executor_model"] == ASTRA
    assert ASTRA in ready["executor_reason"] and "acer" not in ready["executor_reason"].casefold()
    assert ready["models"] == ["astra", "opus"] and ready["priority"] == 0
    assert broker.await_count == 1
    async with sqlite_db() as db:
        task = await db.get(pm.Task, ("main", key))
        assert task.responsible == "Acer_Panel" and task.priority == 0
        assert "Рекомендация по модели: Astra / Opus" in task.next_action
        assert "qa_required" in await db.scalars(select(Event.kind))
        assert ready["executor_reason"] in await db.scalars(select(Event.text))
        now = utc_naive_now()
        assert await pm_models.eligible(db, task, now, ("Acer_Panel",)) == ("Acer_Panel",)
        profile = await db.get(Instance, "Acer_Panel")
        profile.client_info = {**profile.client_info, "executor_model": SOL}
        await db.flush()
        # A session that changed to a weaker model is not offered the card again.
        assert await pm_models.eligible(db, task, now, ("Acer_Panel",)) == ()
        profile.client_info = {**profile.client_info, "executor_model": ASTRA}
    lease = await claim(room="main", task_id=key, agent="dot", session="Acer_Panel", lease_seconds=300)
    assert lease["fencing_token"] == 1


@pytest.mark.asyncio
async def test_report_freshness_and_principal(sqlite_db):
    now = utc_naive_now()
    await add(sqlite_db, _profile("Acer_Office", None, age=45), _profile("Acer_Vera", TERRA, "fake"),
              _profile("Acer_Panel", ASTRA, age=16))
    model = {"declared": SONNET}
    await add(sqlite_db, Reg(executor_id="Acer_Office", principal="dot", runtime="Room MCP",
                            machine="box", model=model, epoch=1))
    await add(sqlite_db, Report(executor_id="Acer_Office", at=now - timedelta(minutes=31), body={"model": model}))
    async with sqlite_db() as db:
        assert not await pm.selection.declared_models(db, utc_naive_now())
    await add(sqlite_db, Report(executor_id="Acer_Office", at=now, body={"model": model}))
    async with sqlite_db() as db:
        assert await pm.selection.declared_models(db, utc_naive_now()) == {"Acer_Office": SONNET}
