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
    unless given. With the default cost of a run (5h 10%) the share left after a card is 90 - used, the floor is 5%."""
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
    """Run a deterministic turn of the department PM."""
    for _ in range(5):
        for event in await store.rows():
            if event.get("due"):
                await store.save({**event, "due": None})
        await worker.tick(schedule=False)
    await pm_server_role.intake()


async def pm_test_route(db, name):
    """A deterministic ranked route for a registered Room instance."""
    instance_id = f"fixture-pm-{name}"
    model = "claude-sonnet-5-5"
    inst = await db.get(Instance, instance_id)
    if inst is None:
        inst = Instance(instance_id=instance_id, principal="dot", label=name, epoch=1,
                        client_info={"session": name, "executor_model": model},
                        secret_sha256="0" * 64, last_seen_at=utc_naive_now())
        db.add(inst)
        await db.flush()
    return office_pm.selection._Route("dot", model, instance_id=inst.instance_id, epoch=inst.epoch)


def subscription(monkeypatch, *, registered=True):
    """Enable the PM role and return the mock that answers its model requests."""
    if registered:
        async def routes(db, now, project, goal, **kwargs):
            active, _ = await office_pm.selection.presence(now)
            names = ("Acer_Panel", "Acer_Vera", "Acer_Office", "DOT")
            return {name: await pm_test_route(db, name) for name in names
                    if name.casefold() in active or name == "Acer_Office" and project != "Vera"}
        monkeypatch.setattr(office_pm.selection, "pm_routes", routes)
    monkeypatch.setattr(office_pm, "_policy", AsyncMock(return_value=SimpleNamespace(
        allowed=True, prompt="Проект и агент", receipt={"version": 1})))
    broker = AsyncMock(return_value=(json.dumps({
        **dict.fromkeys(pm_brief.FIELDS, "Проверить пульт на телефоне"),
        "complexity": "standard", "model": "sonnet", "qa_required": True,
        "work_estimate": {"hours": 2.5, "reason": "Проверка поведения на телефоне"},
        "decision_reason": "Обычная доработка"}), {}))
    tickets = {}
    jobs = {}

    async def request(path, *, post=None, key=None, **params):
        if path.startswith("queues/"):
            return {"ready": True, "no_paid": True}
        if path != "jobs":
            return jobs[int(path.split("/")[1])]
        if key not in tickets:
            text, _ = await broker(agent=post["labels"]["agent"], **post, **params)
            job_id = len(jobs) + 1
            tickets[key] = job_id
            jobs[job_id] = {"job_id": job_id, "labels": post["labels"], "trace_id": post["trace_id"],
                            "status": "done", "text": text}
        return {"job_id": tickets[key]}

    monkeypatch.setenv("PM_ENGINE", "on")
    monkeypatch.setattr(roles, "ROLES", {})
    roles.register(pm_server_role.ROLE)
    monkeypatch.setattr(studio_broker, "request", request)
    return broker
