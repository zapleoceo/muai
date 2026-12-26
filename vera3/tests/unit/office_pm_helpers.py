"""Deterministic PM subscription for local Room integration tests."""
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dashboard.console import office_pm, pm_brief, pm_server_role, studio_broker
from dashboard.console.department import roles, store, worker
from sqlalchemy import select
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_presence
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now


def listening(instance, at, room="main", pool=False, poll_s=0):
    """Mark a verified Room poll. A message alone does not make a session a listener.

    poll_s is the declared interval between polls, 0 for a constant listener."""
    info = instance.client_info
    instance.client_info = {**info, pm_presence.LISTENER: {
        "epoch": instance.epoch, "session": info["session"], "room": room, "at": at.isoformat(), "pool": pool,
        **({"poll_s": poll_s} if poll_s else {})}}
    return instance


def quota(instance_id, principal="dot", used=40, runtime="Room MCP", epoch=1, *, age=0, address=None,
          provider="claude", **fields):
    """The registration of a session with a passport from get_usage. A PM card needs it to be handed out.

    used: percent of both windows, age: minutes since the measurement, address: the account, one per session
    unless given. With the default cost of a run (5h 10%) the share left after a card is 90 - used."""
    at = datetime.now(UTC) - timedelta(minutes=age)
    resets = (at + timedelta(hours=4)).isoformat()
    limits = [{"window": window, "percent_used": used, "resets_at": resets, "measured_at": at.isoformat()}
              for window in ("5h", "week")]
    return Reg(executor_id=instance_id, principal=principal, epoch=epoch, runtime=runtime, machine="box",
               limits=limits, limits_source="get_usage", limits_measured_at=at.replace(tzinfo=None),
               account_provider=provider, account_label=address or f"{instance_id.casefold()}@example.test",
               **fields)


async def listen(sqlite_db, label, at=None):
    async with sqlite_db() as db:
        listening(await db.scalar(select(Instance).where(Instance.label == label)), at or utc_naive_now())


async def coordinator_on(sqlite_db, at, label="PM_Astra_Acer"):
    """A registered coordinator session that polls Room at this moment."""
    async with sqlite_db() as db:
        known = await db.scalar(select(Instance.instance_id).where(Instance.label == label))
    if not known:
        await register_instance(principal="dot", label=label, session=label,
                                client_info={"executor_model": "gpt-6.2-sol"})
    async with sqlite_db() as db:
        inst = await db.scalar(select(Instance).where(Instance.label == label))
        listening(inst, at).last_seen_at = at


async def pm_turn() -> None:
    """The engine takes the queued briefs, asks the model and applies its answer. Pauses are skipped."""
    for _ in range(5):
        for event in await store.rows():
            if event.get("due"):
                await store.save({**event, "due": None})
        await worker.tick(schedule=False)
    await pm_server_role.intake()  # what the event waits for becomes the reason of the brief


def subscription(monkeypatch, *, registered=True):
    """The PM role is on. The returned mock stands for its model: arguments of the request, (text, meta) in reply."""
    if registered:
        async def routes(db, now, project, goal, **kwargs):
            active, _ = await office_pm.selection.presence(now)
            names = ("Acer_Panel", "Acer_Vera", "Acer_Office", "DOT")
            return {name: office_pm.selection._Route("dot", "claude-sonnet-5-5") for name in names
                    if name.casefold() in active or name == "Acer_Office" and project != "Vera"}
        monkeypatch.setattr(office_pm.selection, "pm_routes", routes)
    monkeypatch.setattr(office_pm, "_policy", AsyncMock(return_value=SimpleNamespace(
        allowed=True, prompt="Проект и агент", receipt={"version": 1})))
    broker = AsyncMock(return_value=(json.dumps({
        **dict.fromkeys(pm_brief.FIELDS, "Проверить пульт на телефоне"),
        "complexity": "standard", "model": "sonnet", "qa_required": True,
        "decision_reason": "Обычная доработка"}), {}))
    jobs = {}

    async def request(path, *, post=None, key=None, **params):
        if path.startswith("queues/"):
            return {"ready": True, "no_paid": True}
        if path != "jobs":
            return jobs[int(path.split("/")[1])]
        if key not in jobs:
            text, _ = await broker(agent=post["labels"]["agent"], **post, **params)
            jobs[key] = len(jobs) // 2 + 1
            jobs[jobs[key]] = {"job_id": jobs[key], "labels": post["labels"], "trace_id": post["trace_id"],
                               "status": "done", "text": text}
        return {"job_id": jobs[key]}

    monkeypatch.setenv("PM_ENGINE", "on")
    monkeypatch.setattr(roles, "ROLES", {})
    roles.register(pm_server_role.ROLE)
    monkeypatch.setattr(studio_broker, "request", request)
    return broker
