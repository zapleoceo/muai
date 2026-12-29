"""PM cost and review boundaries across initial selection, retry and claim."""
import json
from datetime import timedelta

import pytest
from dashboard.console import office_pm as pm
from dashboard.console import pm_brief
from dashboard.console.studio_team import state as st
from office_pm_helpers import listening, pm_turn, quota, subscription
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_routing import here
from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_executor_selection, pm_lease_refusal, pm_model_fit
from vera_shared.room.lease_instances import register_instance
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


async def _candidate(sqlite_db, name, model):
    registered = await register_instance(principal="dot", label=name, session=name,
                                         client_info={"executor_model": model})
    ident = registered["instance_id"]
    async with sqlite_db() as db:
        inst = await db.get(Instance, ident)
        listening(inst, utc_naive_now())
        db.add(quota(ident, epoch=inst.epoch))
    await add(sqlite_db, here(name))
    return registered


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


def test_room_origin_keeps_owner_approval_without_attributing_the_request():
    from vera_shared.office.request_terms import OWNER_WAITS, terms

    row = {"project": "vera", "id": "room-card", "title": "Цвет иконки", "trusted": False,
           "event_id": None, "room_event_id": 7, "goal": "Изменить цвет иконки. " + terms(owner=False)}
    request = pm_brief.messages(row, "PM", [], include_work_estimate=False)
    payload = json.loads(request[1]["content"])
    assert payload["source"] == "office_card"
    assert payload["goal"].strip() == "Изменить цвет иконки."
    assert payload["trusted"] is False
    result = pm_brief.brief(row, json.dumps(SIMPLE))
    assert OWNER_WAITS in result["brief"]
    assert "Просьба не от владельца" not in result["brief"]
    assert result["complexity"] == "simple"
    assert result["qa_required"]


def test_risk_in_verification_requires_qa_without_changing_work_complexity():
    row = {"trusted": True, "title": "Показать статус сервиса", "goal": "Добавить статус на экран"}
    reply = dict(SIMPLE, **{"Проверка в проде": "Использовать чтение без изменения прав доступа"},
                 complexity="standard", model="sol")
    assert pm_brief.decision(row, reply)["complexity"] == "standard"
    assert pm_brief.decision(row, reply)["qa_required"]
    reply["Нужно"] = "Изменить права доступа к статусу"
    assert pm_brief.decision(row, reply)["complexity"] == "complex"


def test_cosmetic_change_can_require_independent_review():
    row = {"trusted": True, "title": "Цвет иконки", "goal": "Изменить цвет иконки"}
    result = pm_brief.decision(row, dict(SIMPLE, qa_required=True))
    assert result["complexity"] == "simple" and result["qa_required"]
    assert result["models"][0] == "terra"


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
    """A weaker live session can be assigned with QA; Astra leads only while the choice is open."""
    broker = subscription(monkeypatch, registered=False)
    recommendation = dict(SIMPLE, complexity="complex", model="astra", qa_required=True)
    broker.return_value = json.dumps(recommendation), {}
    unassigned = await pm.enqueue(task_id="test-urgent", project="Vera", title="Пульт",
                                  goal="Поменять цвет иконки", trusted=True, priority=0)
    await pm_turn()
    wait = await st.require(pm.KIND, unassigned)
    assert wait["state"] == "ready" and wait["stage"] == pm.CHOOSING and pm_lease_refusal.waiting() in wait["reason"]
    assert "Ожидает исполнителя" in wait["reason"] and "Astra / Opus" in wait["reason"]
    panel = await _candidate(sqlite_db, "Acer_Panel", SOL)
    panel_id = panel["instance_id"]
    # A new issue exercises initial selection. The first card already belongs to delivery.
    key = await pm.enqueue(task_id="test-routed", project="Vera", title="Пульт",
                           goal="Поменять цвет кнопки", trusted=True, priority=0)
    await pm_turn()
    ready = await st.require(pm.KIND, key)
    assert ready["state"] == "ready" and ready["executor_model"] == SOL, ready.get("reason")
    assert (ready["executor_instance"], ready["executor_epoch"]) == (panel_id, panel["epoch"])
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
        assert await pm_executor_selection.eligible(db, task, now, (panel_id,)) == (panel_id,)
    astra_id = (await _candidate(sqlite_db, "Acer_Vera", ASTRA))["instance_id"]
    async with sqlite_db() as db:
        pending = await db.get(pm.Task, ("main", unassigned))
        bound = await db.get(pm.Task, ("main", key))
        candidates = (panel_id, astra_id)
        now = utc_naive_now()
        assert await pm_executor_selection.eligible(db, pending, now, candidates) == (astra_id, panel_id)
        assert await pm_executor_selection.eligible(db, bound, now, candidates) == (panel_id,)
    lease = await claim(room="main", task_id=key, agent="dot", session="Acer_Panel",
                        instance=panel["instance"], lease_seconds=300)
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
