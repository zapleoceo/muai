"""PM cost and review boundaries across initial selection, retry and claim."""
import json
from datetime import timedelta

import pytest
from dashboard.console import office_pm as pm
from dashboard.console.inbox import delivery
from dashboard.console.studio_team import state as st
from office_pm_helpers import subscription
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_routing import here
from test_office_pm import retry
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_models
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lifecycle import TaskBusy, claim
from vera_shared.timeutil import utc_naive_now

TERRA = "codex-sub/gpt-6.1-terra"
ASTRA = "gpt-6.3-astra"
SONNET = "claude-sonnet-5-5"
SIMPLE = {**dict.fromkeys(pm.FIELDS, "Проверить иконку"), "complexity": "simple",
          "model": "terra", "qa_required": False, "decision_reason": "Только цвет иконки"}


def _profile(session, model, principal="dot", age=0):
    return Instance(instance_id=session, principal=principal, epoch=1, label="Acer_Other",
                    secret_sha256="0" * 64, client_info={"session": session, "executor_model": model},
                    last_seen_at=utc_naive_now() - timedelta(minutes=age))


@pytest.mark.parametrize("scope", ["архитектура", "изменение прав", "права доступа", "оплата", "обновление БД",
                                   "миграция", "изменить логику", "неоднозначная схема", "платёж"])
def test_risk_never_bypasses_qa(scope):
    result = pm._decision({"trusted": True, "title": "иконка", "goal": scope}, SIMPLE)
    assert result["complexity"] == "complex" and result["qa_required"]
    assert result["models"] == ["astra", "opus"]


def test_ordinary_and_ambiguous():
    row = {"trusted": True, "title": "Пульт", "goal": "добавить поле"}
    normal = pm._decision(row, dict(SIMPLE, complexity="standard", model="sol"))
    assert not normal["qa_required"] and normal["models"] == ["sol", "sonnet"]
    review = dict(SIMPLE, complexity="standard", model="sol", qa_required=True,
                  decision_reason="Нужна проверка нескольких связанных сценариев")
    assert pm._decision(row, review)["qa_required"]
    assert pm._decision(row, dict(SIMPLE, model="unknown"))["complexity"] == "complex"
    assert pm._decision(row, SIMPLE)["qa_required"]
    assert not pm._decision(dict(row, trusted=False), SIMPLE)["qa_required"]
    assert pm_models.family("sonnet") is None
    assert pm_models.family("claude-sonnet-5-5-opus") is None


@pytest.mark.asyncio
async def test_ready_retry_no_second_call_and_redelivery(sqlite_db, monkeypatch):
    broker = subscription(monkeypatch, registered=False)
    broker.return_value = json.dumps(SIMPLE), {}
    await add(sqlite_db, here("Acer_Panel"), _profile("Acer_Panel", ASTRA))
    key = await pm.enqueue(task_id="test-urgent", project="Vera", title="Пульт",
                           goal="Поменять цвет иконки", trusted=True, priority=0)
    assert await pm.tick()
    wait = await st.require(pm.KIND, key)
    assert wait["state"] == "retry" and "Terra" in wait["reason"] and wait["executor_model"] is None
    await add(sqlite_db, here("Acer_Vera"), _profile("Acer_Vera", TERRA))
    await retry(key)
    ready = await st.require(pm.KIND, key)
    assert ready["executor_model"] == TERRA and ready["priority"] == 0 and broker.await_count == 1
    async with sqlite_db() as db:
        task = await db.get(pm.Task, ("main", key))
        assert task.responsible == "Acer_Vera" and not task.priority
        assert "qa_required" not in await db.scalars(select(Event.kind))
        assert await pm_models.eligible(db, task, utc_naive_now(), ("Acer_Panel", "Acer_Vera")) == ("Acer_Vera",)
    with pytest.raises(TaskBusy, match="room_executor_register"):
        await claim(room="main", task_id=key, agent="dot", session="Acer_Panel", lease_seconds=300)
    async with sqlite_db() as db:
        profile = await db.get(Instance, "Acer_Vera")
        profile.client_info = {**profile.client_info, "executor_model": SONNET}
        await db.flush()
        task = await db.get(pm.Task, ("main", key))
        now = utc_naive_now()
        item = Item(kind="inbox_delivery", id=key, body={"state": "sent", "target": task.responsible,
                                                       "at": now.isoformat(), "deadline": now.isoformat()})
        assert not await delivery._advance(db, item, task, now)
        assert item.body["state"] == "waiting_model"
        db.add(item)
    await add(sqlite_db, here("DOT", "codex"), _profile("DOT", "claude-haiku-5-5", "codex"))
    async with sqlite_db() as db:
        task = await db.get(pm.Task, ("main", key))
        item = await db.get(Item, ("inbox_delivery", key))
        await delivery._advance(db, item, task, utc_naive_now())
        assert task.responsible == "DOT" and item.body["state"] == "sent"
        task.responsible = "Acer_Panel"
        await record_event(db, room="main", task_id=key, kind="metadata_updated", agent="owner",
                           source_kind="human", data={"before": {"responsible": "DOT"},
                                                      "after": {"responsible": "Acer_Panel"}})
        await db.flush()
        assert not await pm_models.refusal(db, task, utc_naive_now(), "dot", "Acer_Panel", None)
        assert await pm_models.refusal(db, task, utc_naive_now(), "codex", "DOT", None)
        task.responsible = "DOT"
    await claim(room="main", task_id=key, agent="codex", session="DOT", lease_seconds=300)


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
