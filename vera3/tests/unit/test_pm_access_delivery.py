"""New PM assignments require current project evidence, not historical watchers."""
from datetime import timedelta

import pytest
from dashboard.console import office_pm as pm
from dashboard.console.inbox import delivery, selection
from dashboard.console.studio_team import state as st
from office_pm_helpers import subscription
from test_inbox_dispatch import add
from test_inbox_routing import here
from test_office_pm import retry
from test_pm_complexity import SONNET, _profile
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def _grant(version, *names):
    return Grant(room="main", project="vera", principals=list(names), version=version,
                 changed_by="owner", reason="synthetic")


def _reg(name, runtime="Room MCP"):
    return Reg(executor_id=name, principal="dot", epoch=1, runtime=runtime, machine="Acer")


async def test_project_grant_reroutes_without_waking_old_sessions(sqlite_db, monkeypatch):
    broker = subscription(monkeypatch, registered=False)
    await add(sqlite_db, _grant(1, "claude"), here("Acer_Panel"), _profile("Acer_Panel", SONNET),
              here("Archive", "claude", minutes=16), _profile("Archive", SONNET, "claude"))
    key = await pm.enqueue(task_id="access-demo", title="Пульт", goal="Добавить поле",
                           project="Vera", trusted=True)
    await pm.tick()
    wait = await st.require(pm.KIND, key)
    assert wait["state"] == "retry" and "доступ" in wait["reason"]
    await add(sqlite_db, here("Live", "claude"), _profile("Live", SONNET, "claude"))
    await retry(key)
    ready = await st.require(pm.KIND, key)
    assert ready["responsible"] == "Live" and ready["executor_principal"] == "claude"
    await add(sqlite_db, _grant(2, "dot"))
    async with sqlite_db() as db:
        task = await db.get(pm.Task, ("main", key))
        now = utc_naive_now()
        ticket = Item(kind="inbox_delivery", id=key, body={"state": "sent", "target": "Live",
                      "at": now.isoformat(), "deadline": (now + timedelta(seconds=90)).isoformat()})
        await delivery._advance(db, ticket, task, now)
        assert task.responsible == "Acer_Panel" and ticket.body["state"] == "sent"
    assert broker.await_count == 1


async def test_rank_and_decline(sqlite_db, monkeypatch):
    broker = subscription(monkeypatch, registered=False)
    await add(sqlite_db, _grant(1, "dot"))
    for name, runtime, minutes in (("Acer_Panel", "aibroker-paid", 2),
                                   ("Quick", "aibroker-paid", 0), ("Local", "Room MCP", 3)):
        await add(sqlite_db, _profile(name, SONNET), here(name, minutes=minutes))
        await add(sqlite_db, _reg(name, runtime))
    key = await pm.enqueue(task_id="decline-demo", title="Пульт", goal="Добавить поле",
                           project="Vera", trusted=True)
    await pm.tick()
    assert (await st.require(pm.KIND, key))["responsible"] == "Acer_Panel"
    now = utc_naive_now()
    await add(sqlite_db, Offer(offer_id="no", room="main", task_id=key, executor_id="Acer_Panel",
                              round=1, offer_epoch=1, state="declined", expires_at=now, answered_at=now))
    async with sqlite_db() as db:
        task = await db.get(pm.Task, ("main", key))
        ticket = Item(kind="inbox_delivery", id=key, body={"state": "sent", "target": task.responsible,
                      "at": now.isoformat(), "deadline": (now + timedelta(seconds=90)).isoformat()})
        await delivery._advance(db, ticket, task, utc_naive_now())
        assert task.responsible == "Local"
        # Recovery of an unclaimed assignment must send one genuinely new request.
        ticket.body = {"state": "queued", "at": now.isoformat(), "attempt": 6}
        await delivery._advance(db, ticket, task, utc_naive_now())
        assert ticket.body["state"] == "sent" and ticket.body["attempt"] == 6
        task.lease_holder = "dot"
        task.lease_until = now + timedelta(minutes=1)
        task.holder_session = "Local"
        await delivery._advance(db, ticket, task, utc_naive_now())
        assert task.responsible == "Local" and ticket.body["state"] == "accepted"
    assert broker.await_count == 1


async def test_external_assessment_does_not_need_a_checkout(sqlite_db):
    await add(sqlite_db, _grant(1, "other"), _profile("Acer_Vera", SONNET), here("Acer_Vera"))
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, utc_naive_now(), "Vera", "Оценить сигнал",
                                           access_required=False)
        assert list(routes) == ["Acer_Vera"]


async def test_pm_retries_the_only_executor_after_a_new_signal(sqlite_db, monkeypatch):
    subscription(monkeypatch, registered=False)
    await add(sqlite_db, _grant(1, "dot"), _profile("Acer_Panel", SONNET), here("Acer_Panel"))
    key = await pm.enqueue(task_id="one-executor", title="Пульт", goal="Добавить поле",
                           project="Vera", trusted=True)
    await pm.tick()
    assert (await st.require(pm.KIND, key))["responsible"] == "Acer_Panel"
    deadline = utc_naive_now()
    async with sqlite_db() as db:
        task = await db.get(pm.Task, ("main", key))
        ticket = Item(kind="inbox_delivery", id=key, body={
            "state": "sent", "target": task.responsible, "at": (deadline - delivery.ACK).isoformat(),
            "deadline": deadline.isoformat(), "attempt": 3,
        })
        await delivery._advance(db, ticket, task, deadline)
        assert ticket.body["state"] == "waiting_model"
        await delivery._advance(db, ticket, task, deadline + delivery.ACK)
        assert ticket.body["state"] == "waiting_model"
        fresh = here("Acer_Panel")
        fresh.message_id = "new-signal"
        fresh.created_at = deadline + timedelta(seconds=5)
        db.add(fresh)
        await db.flush()
        await delivery._advance(db, ticket, task, deadline + timedelta(seconds=6))
        assert ticket.body["state"] == "waiting_model"
        await delivery._advance(db, ticket, task, deadline + delivery.ACK)
        assert ticket.body["state"] == "sent" and ticket.body["attempt"] == 6
        assert ticket.body["recipient"] == "dot" and ticket.body["unanswered"] == []
