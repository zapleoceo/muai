"""PM cost and review boundaries across initial selection, retry and claim."""
import json
from datetime import timedelta

import pytest
from dashboard.console import office_pm as pm
from dashboard.console import pm_brief
from dashboard.console.studio_team import state as st
from office_pm_helpers import listening, quota, subscription
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_routing import here
from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_executor_selection, pm_lease_refusal, pm_model_fit
from vera_shared.room.task_take import claim
from vera_shared.timeutil import utc_naive_now

TERRA = "codex-sub/gpt-6.1-terra"
ASTRA = "gpt-6.3-astra"
SOL = "gpt-6.2-sol"
SONNET = "claude-sonnet-5-5"
SIMPLE = {**dict.fromkeys(pm_brief.FIELDS, "Проверить иконку"), "complexity": "simple",
          "model": "terra", "qa_required": False, "decision_reason": "Только цвет иконки",
          "work_estimate": {"hours": 1, "reason": "Изменение и проверка цвета"}}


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


@pytest.mark.parametrize("words", [
    "Доступы к проекту и рабочему месту не проверены", "Оценить сложность", "Возврат на доработку после ОТК",
    "Таблица карточек на экране", "Схема JSON ответа", "Учесть токены модели", "Действуй в пределах полномочий",
    "Исправить правку подписи", "Безопасно повторить подбор"])
def test_words_of_every_brief_are_no_risk(words):
    row = {"trusted": True, "title": "Пульт", "goal": "добавить поле"}
    data = dict(SIMPLE, **{"Зависимости и доступы": words}, complexity="standard", model="sol")
    assert pm_brief.decision(row, data)["complexity"] == "standard"


def test_ordinary_and_ambiguous():
    row = {"trusted": True, "title": "Пульт", "goal": "добавить поле"}
    normal = pm_brief.decision(row, dict(SIMPLE, complexity="standard", model="sol"))
    assert not normal["qa_required"] and normal["models"] == ["sol", "sonnet"]
    review = dict(SIMPLE, complexity="standard", model="sol", qa_required=True,
                  decision_reason="Нужна проверка нескольких связанных сценариев")
    assert pm_brief.decision(row, review)["qa_required"]
    assert pm_brief.decision(row, dict(SIMPLE, model="unknown"))["complexity"] == "complex"
    assert pm_brief.decision(row, SIMPLE)["qa_required"]
    stranger = pm_brief.decision(dict(row, trusted=False), dict(SIMPLE, complexity="standard", model="sol"))
    assert stranger["qa_required"] and stranger["complexity"] == "standard"
    assert pm_model_fit.family("sonnet") == "sonnet" and pm_model_fit.family("Claude Opus 4.1") == "opus"
    assert pm_model_fit.family("claude-sonnet-5-5-opus") is None  # two families: nobody guesses
    assert pm_model_fit.family("gpt-6") is None


@pytest.mark.asyncio
async def test_a_complex_card_waits_only_for_a_live_session_and_prefers_astra(sqlite_db, monkeypatch):
    """Without any session the card waits in «Новые». A weaker free session takes it with a note and QA, a
    session of the recommended family that has come is offered first."""
    broker = subscription(monkeypatch, registered=False)
    recommendation = dict(SIMPLE, complexity="complex", model="astra", qa_required=True)
    broker.return_value = json.dumps(recommendation), {}
    key = await pm.enqueue(task_id="test-urgent", project="Vera", title="Пульт",
                           goal="Поменять цвет иконки", trusted=True, priority=0)
    assert await pm.tick()
    wait = await st.require(pm.KIND, key)
    assert wait["state"] == "ready" and wait["stage"] == pm.CHOOSING and pm_lease_refusal.waiting() in wait["reason"]
    assert "Ожидает исполнителя" in wait["reason"] and "Astra / Opus" in wait["reason"]
    await add(sqlite_db, here("Acer_Panel"), listening(_profile("Acer_Panel", SOL), utc_naive_now()))
    await add(sqlite_db, quota("Acer_Panel"))
    # A new issue exercises initial selection. The first card already belongs to delivery.
    key = await pm.enqueue(task_id="test-routed", project="Vera", title="Пульт",
                           goal="Поменять цвет кнопки", trusted=True, priority=0)
    assert await pm.tick()
    ready = await st.require(pm.KIND, key)
    assert ready["state"] == "ready" and ready["executor_model"] == SOL, ready.get("reason")
    assert SOL in ready["executor_reason"] and "ниже рекомендованной" in ready["executor_reason"]
    assert "acer" not in ready["executor_reason"].casefold()
    assert ready["models"] == ["astra", "opus"] and ready["priority"] == 0 and ready["qa_required"]
    assert broker.await_count == 2
    async with sqlite_db() as db:
        task = await db.get(pm.Task, ("main", key))
        assert task.responsible == "Acer_Panel" and task.priority == 0
        assert "Рекомендация по модели: Astra / Opus" in task.next_action
        assert "qa_required" in await db.scalars(select(Event.kind))
        assert ready["executor_reason"] in await db.scalars(select(Event.text))
        now = utc_naive_now()
        assert await pm_executor_selection.eligible(db, task, now, ("Acer_Panel",)) == ("Acer_Panel",)
    await add(sqlite_db, here("Acer_Vera"), listening(_profile("Acer_Vera", ASTRA), utc_naive_now()), quota("Acer_Vera"))
    async with sqlite_db() as db:
        task = await db.get(pm.Task, ("main", key))
        # The recommended family is offered before the weaker one, nobody is left out.
        assert await pm_executor_selection.eligible(db, task, utc_naive_now(), ("Acer_Panel", "Acer_Vera")) == (
            "Acer_Vera", "Acer_Panel")
    # The session the card was handed to keeps it.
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
