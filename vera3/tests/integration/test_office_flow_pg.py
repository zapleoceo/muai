"""PostgreSQL: a request goes through every service of the Office up to one message to the owner.

The parts have their own tests. These ones look for faults between them: a model outage, a lost executor, a refused
review and a request of a stranger. A step that is broken today is a strict xfail with the place named.
"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from dashboard.console.inbox import jobs, store
from dashboard.console.studio_team import state as st
from office_flow_kit import (
    ASSIGN,
    EXECUTOR,
    Telegram,
    Worker,
    arrive,
    card,
    expire,
    require_code_review,
    review,
    triage,
)
from server_dispatcher.queue_client import QueueResult
from sqlalchemy import select
from test_inbox_live_path_pg import conn as live_path  # noqa: F401
from vera_mcp import room_outgoing_tool, zalo_send
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.office import task_intake
from vera_shared.office.acl import OfficePrincipal
from vera_shared.office.outbound import SendRefused
from vera_shared.office.owner_task import console_origin, owner_acts
from vera_shared.room import watchdog
from vera_shared.room.task_errors import StaleLease, TaskBusy
from vera_shared.room.task_lifecycle import release, update
from vera_shared.timeutil import utc_naive_now

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("live_path")]
SHA, FIXED = "a" * 40, "c" * 40
RESULT = "Список книг собран, он лежит в общей папке."


async def _owner_asks() -> str:
    return await arrive("Собери список книг по садоводству", source="vera_chat", meta={"role": "user"})


async def _assigned() -> str:
    """The owner's request is already a card that waits for an executor and needs a review."""
    task_id = await _owner_asks()
    assert await triage()
    await require_code_review(task_id)
    return task_id


async def _finish(worker: Worker, task_id: str, sha: str) -> None:
    revision = await worker.submit(task_id, sha)
    assert await review(task_id, revision, sha, approved=True, reason="Список полный") == "qa_passed"
    await worker.close(task_id, RESULT)


async def _reported_once(telegram: Telegram, task_id: str) -> None:
    assert (await card(task_id)).status == "done"
    [message] = await telegram.deliver()
    assert RESULT in message and task_id in message
    assert not await triage()
    assert len(await telegram.deliver()) == 1


async def _refused(worker: Worker) -> str:
    """The review sent the work back, and the executor returned the card."""
    task_id = await _assigned()
    await worker.take(task_id)
    revision = await worker.submit(task_id, SHA)
    verdict = await review(task_id, revision, SHA, approved=False, reason="Нет авторов")
    assert verdict == "qa_rejected"
    with pytest.raises(TaskBusy, match="ОТК"):
        await release(**worker.lease(task_id), status="done", owner_result=RESULT)
    await release(**worker.lease(task_id), status="open", note="Нужны авторы")
    return task_id


async def test_owner_request_ends_with_one_message():
    telegram = Telegram()
    task_id = await _owner_asks()
    assert await triage()
    made = await card(task_id)
    assert (made.status, made.lease_holder) == ("open", None)
    ident = task_id.removeprefix("vera-inbox-")
    assert [(ref["kind"], ref["ref"]) for ref in made.refs] == [("event", ident)]
    assert (await st.find(store.RECEIPT, ident))["dispatcher_by"].startswith("queue:agent.office")
    await require_code_review(task_id)

    worker = await Worker.enter("Duet")
    assert await worker.take_next() == task_id
    revision = await worker.submit(task_id, SHA)
    with pytest.raises(TaskBusy, match="ОТК"):
        await release(**worker.lease(task_id), status="done", owner_result=RESULT)
    assert await review(task_id, revision, SHA, approved=True, reason="Список полный") == "qa_passed"
    assert await telegram.deliver() == []
    await worker.close(task_id, RESULT)
    await _reported_once(telegram, task_id)


@pytest.mark.parametrize("failure", [QueueResult("timeout", 1), QueueResult("ok", 1, text="не JSON")],
                         ids=["silent", "garbage"])
async def test_model_outage_loses_nothing_and_tells_the_owner_nothing(failure):
    telegram = Telegram()
    task_id = await _owner_asks()
    ident = task_id.removeprefix("vera-inbox-")
    assert await triage(failure)
    assert await card(task_id) is None
    assert (await st.find(store.RECEIPT, ident))["decision"] == "pending"
    assert await telegram.deliver() == []

    # The input has its next attempt planned. Only the clock is moved here.
    waiting = await st.find(jobs.INPUT, ident)
    assert waiting["due"] > jobs.stamp(utc_naive_now())
    await st.put(jobs.INPUT, ident, {**waiting, "due": jobs.stamp(utc_naive_now())})
    assert await triage(ASSIGN)
    await require_code_review(task_id)
    worker = await Worker.enter("Duet")
    assert await worker.take_next() == task_id
    await _finish(worker, task_id, SHA)
    await _reported_once(telegram, task_id)


async def test_another_executor_finishes_after_the_first_is_lost():
    telegram = Telegram()
    task_id = await _assigned()
    lost, other = await Worker.enter("Duet"), await Worker.enter("Duet-2")
    assert await lost.take_next() == task_id
    assert await other.take_next() is None
    await expire(task_id)
    await watchdog.run_once(utc_naive_now() + timedelta(days=1))
    assert await other.take_next() == task_id

    with pytest.raises(StaleLease):
        await update(**lost.lease(task_id), note="Продолжаю")
    with pytest.raises(StaleLease):
        await release(**lost.lease(task_id), status="done", owner_result="Поздний итог")
    await _finish(other, task_id, SHA)
    await _reported_once(telegram, task_id)


async def test_refused_work_is_taken_again_and_finished():
    telegram = Telegram()
    task_id = await _refused(await Worker.enter("Duet"))
    assert (await card(task_id)).status == "open"
    async with get_session() as db:
        told = list(await db.scalars(select(RoomMessageRow.body).where(
            RoomMessageRow.task_id == task_id, RoomMessageRow.to_agent == EXECUTOR)))
    assert any("Нет авторов" in body for body in told)
    assert await telegram.deliver() == []

    other = await Worker.enter("Duet-2")
    await other.take(task_id)
    await _finish(other, task_id, FIXED)
    await _reported_once(telegram, task_id)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "room/review_guard.review_condition: любая прошлая сдача считается проверкой в ходе, поэтому карточку после "
    "отказа ОТК и возврата в open не выдаёт очередь. Взять её можно только по номеру."))
async def test_refused_work_returns_to_the_queue():
    task_id = await _refused(await Worker.enter("Duet"))
    given = await (await Worker.enter("Duet-2")).take_next()
    assert given == task_id


async def test_strangers_request_sends_nothing_out(monkeypatch):
    """The card exists, but only a task of the owner lets a message leave."""
    outside: list[dict[str, str]] = []

    async def receiver(route: str, body: dict[str, str], timeout: float) -> dict[str, object]:
        if route == "send":
            outside.append(body)
        return {"ready": True, "result": "sent"}

    monkeypatch.setenv("ZALO_SEND_SOCKET", "/fixture/send.sock")
    monkeypatch.setattr(zalo_send, "_ask", receiver)

    async def step(name: str, task_id: str, agent: str = "claude", **kw: bool) -> dict[str, object]:
        request = SimpleNamespace(scope={"mcp_client": agent})
        ctx = SimpleNamespace(request_context=SimpleNamespace(request=request))
        return await room_outgoing_tool.room_task_outgoing(
            task_id, name, "zalo", "user:202", "Список книг готов", ctx, to="Сосед", **kw)

    telegram = Telegram()
    foreign = await arrive("Пришлите соседу список книг", source="telegram",
                           meta={"author_role": "counterparty", "direction": "received"})
    assert await triage()
    assert (await card(foreign)).status == "open"
    assert (await step("prepare", foreign))["check_enough"] is False
    with pytest.raises(SendRefused, match="owner_confirmation_required"):
        await step("ok", foreign, EXECUTOR)
    with pytest.raises(SendRefused, match="check_required"):
        await step("start", foreign)
    with pytest.raises(SendRefused, match="owner_answer_not_found"):
        await step("start", foreign, owner_confirmed=True)
    assert outside == [] and await telegram.deliver() == []

    # The same message under the owner's own task leaves once.
    with owner_acts():
        origin = console_origin()
    own = (await task_intake.submit(
        OfficePrincipal("office_dashboard", "Vera"), key="flow", title="Список книг",
        body="Напиши соседу, что список готов", origin=origin, result_recipient={"channel": "console"}))["task_id"]
    assert (await step("prepare", own))["check_enough"] is True
    await step("ok", own, EXECUTOR)
    assert (await step("start", own))["step"] == "sent"
    assert len(outside) == 1
