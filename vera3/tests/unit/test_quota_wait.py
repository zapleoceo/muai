"""An event of a server role waits for the reset of the subscription quota without spending its attempts."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from dashboard.console import office_pm, pm_brief_role
from dashboard.console.department import role_worker, roles, store, worker
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from test_department_sending import (  # noqa: F401 - broker and role are fixtures
    add,
    broker,
    role,
    tick,
)
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.inbox import event_repo as repo
from vera_shared.office import pm_engine
from vera_shared.timeutil import owner_local

pytestmark = pytest.mark.asyncio
# What the Broker answers now, and what it answered before it named the reason.
QUOTA = {"status": "error", "error_code": "quota_exhausted", "retry_at": None}
OLD = {"status": "error", "error_code": "internal_error", "retry_at": None}


def spent(until: datetime | None) -> dict:
    return QUOTA | {"retry_at": until and until.isoformat()}


def left(row: dict) -> float:
    return (datetime.fromisoformat(row["due"]) - datetime.now(UTC)).total_seconds()


async def test_the_event_waits_for_the_reset_and_goes_on(broker, role):  # noqa: F811
    reset = datetime.now(UTC) + timedelta(hours=11)
    broker.status = spent(reset)
    event = await add()
    await tick(4)
    row = await store.require(event["id"])
    assert row["state"] == "queued" and abs(left(row) - role_worker.QUOTA_PAUSE) < 10 and len(broker.posts) == 1
    assert "error" not in row and not row.get("broken") and row["failures"] == 0
    said = f"Ждёт лимита подписки до {owner_local(reset):%d.%m %H:%M}"
    assert [step["message"] for step in row["trace"]].count(said) == 1 and row["trace"][-1]["message"] == said
    broker.status = {}
    await tick(2, wait=True)
    row = await store.require(event["id"])
    assert row["state"] == "done" and len(broker.posts) == 2 and not row["waits"]


@pytest.mark.parametrize("answer, pause", [
    (spent(None), role_worker.QUOTA_PAUSE), ({"status": "error", "error_code": "quota_exhausted"}, 1800),
    (spent(None) | {"retry_at": "soon"}, 1800), (spent(datetime(2026, 1, 1, tzinfo=UTC)), 60),
    (spent(datetime(2099, 1, 1, tzinfo=UTC)), 1800)])
async def test_an_unknown_or_past_reset_is_asked_again_rarely(broker, role, answer, pause):  # noqa: F811
    broker.status = answer
    event = await add()
    await tick(2)
    assert abs(left(await store.require(event["id"])) - pause) < 10


async def test_waiting_never_spends_the_attempts_but_real_failures_do(broker, role):  # noqa: F811
    event = await add()
    broker.status = spent(None)
    await tick(12, wait=True)
    assert (await store.require(event["id"]))["state"] == "queued" and len(broker.posts) == 6
    broker.status = {"status": "error", "error_code": "cli_failed"}
    await tick(12, wait=True)
    row = await store.require(event["id"])
    assert row["state"] == "failed" and "cli_failed" in row["error"]
    assert len(broker.posts) == 6 + 1 + worker.REPAIRS


@pytest.mark.parametrize("answer", [OLD, {"status": "error", "error_code": "subscription_only_unavailable"}])
async def test_the_old_answer_of_the_broker_works_as_before(broker, role, answer):  # noqa: F811
    broker.status = answer
    event = await add()
    await tick(12, wait=True)
    assert (await store.require(event["id"]))["state"] == "failed" and len(broker.posts) == 1 + worker.REPAIRS


async def _messages() -> list[RoomMessageRow]:
    async with get_session() as db:
        return list(await db.scalars(select(RoomMessageRow).order_by(RoomMessageRow.id)))


async def test_the_brief_shows_one_wait_and_duet_and_dot_hear_it_once(broker, monkeypatch):  # noqa: F811
    monkeypatch.setenv("PM_ENGINE", "on")

    async def prepare(_row):
        return roles.Request([{"role": "user", "content": "ТЗ"}])

    async def apply(_row, answer):
        return roles.Done(answer.text)

    roles.register(roles.Role("pm", "PM", "agent.office.pm", prepare, apply))
    async with st.atomic():
        await st.put(office_pm.KIND, "studio-1", {
            "state": "queued", "project": "Vera", "title": "Пульт", "goal": "Добавить поле", "event_id": None,
            "trusted": False, "priority": 0, "attempts": 0, "sources": ["studio-1"], "reason": "Готовится ТЗ PM"})
        await st.put(repo.RECEIPT, "studio-1", {"task_id": "studio-1", "pm_preparing": True, "reason": "Готовится ТЗ PM"})
    seen = set()

    async def follow(times):
        for _ in range(times):
            await tick(wait=True)
            await pm_brief_role.intake()
            row = await st.require(office_pm.KIND, "studio-1")
            assert row["state"] == "queued"
            seen.add(row["reason"])

    await pm_brief_role.intake()
    first = spent(datetime.now(UTC) + timedelta(hours=2))
    broker.status = first
    await follow(6)  # also while the next request is on its way
    said = f"Ждёт лимита подписки до {owner_local(datetime.fromisoformat(first['retry_at'])):%d.%m %H:%M}"
    assert seen == {"Готовится ТЗ PM", said}
    broker.status = spent(None)
    await follow(4)
    told = await _messages()
    assert {m.to_agent for m in told} == set(pm_engine.PRIVATE_RECIPIENTS) and len(told) == 2
    assert all(said in m.body and m.status == "info" for m in told)
    receipt = await st.require(repo.RECEIPT, "studio-1")
    assert receipt["pm_preparing"] and receipt["reason"] == "Ждёт лимита подписки, время сброса неизвестно"
