"""One manager request per lost connection. Never guess identity or evict a live lease."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from hashlib import sha256

from sqlalchemy import and_, exists, or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_model_fit, pm_owner_choice
from vera_shared.office.intake_common import office_room
from vera_shared.office.live_signal import WORKING, signal_of
from vera_shared.office.pm_presence import (
    KEY,
    REPORT_INTERVAL,
    SYNC_GRACE,
    detached,
    sync_due,
)
from vera_shared.office.pm_recovery import recover
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.messages import add_message
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.personal import rights_names
from vera_shared.room.review_guard import under_review
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

from dashboard.console.areas import PERSONAL, area_of, load_rules
from dashboard.console.writer_kind import is_executor

log = logging.getLogger(__name__)
SILENT = timedelta(minutes=15)
HISTORY = timedelta(minutes=30)
MAX_REQUESTS = 100


def _check_at(client, seen):
    due = sync_due(client.client_info or {}, client.epoch, seen)
    return max(seen + SILENT, due + SYNC_GRACE) if due else seen + SILENT


def _manager(info, reg):
    report = reg.model if reg and isinstance(reg.model, dict) else {}
    models = {m for m in (info.get("executor_model"), report.get("declared"))
              if isinstance(m, str) and m}
    if len(models) != 1:
        return None
    model = pm_model_fit.family(models.pop())
    if model in ("terra", "sol", "astra"):
        return "dot"
    if model in ("haiku", "sonnet", "opus"):
        return "claude-duet"
    return None


async def _binding(db, task):
    if task.holder_instance:
        query = select(Instance).where(Instance.instance_id == task.holder_instance,
                                       Instance.epoch == task.holder_epoch)
    elif task.holder_session:
        query = select(Instance).where(Instance.client_info["session"].as_string() == task.holder_session)
    else:
        return None
    query = query.where(Instance.principal == task.lease_holder)
    matches = list(await db.scalars(query.limit(2).with_for_update(skip_locked=True)))
    return matches[0] if len(matches) == 1 else None


async def _pulse(db, client):
    reg = await db.get(Reg, client.instance_id, with_for_update={"read": True})
    if reg and (reg.epoch, reg.principal) != (client.epoch, client.principal):
        reg = None
    seen = max(reg.last_seen_at, client.last_seen_at) if reg else client.last_seen_at
    signal = signal_of(client.client_info)
    # A working program is not silent. An idle one that holds a card is, as before.
    return reg, max(seen, signal.beat) if signal and signal.state == WORKING else seen


async def _answer(db, client, now):
    info = client.client_info
    state = info.get(KEY, {})
    if not isinstance(state, dict) or state.get("status") != "waiting":
        return
    _, seen = await _pulse(db, client)
    if client.epoch != state["epoch"] or seen.isoformat() > state["seen"]:
        client.client_info = {**info, KEY: {**state, "status": "returned"}}
        return
    answer = await db.scalar(select(Message.body).where(
        Message.room == office_room(), Message.in_reply_to == state["request"],
        Message.id > state["message"], Message.from_agent == state["manager"],
        Message.body.in_(("unreachable", "archived"))).order_by(Message.id).limit(1))
    if answer or now.isoformat() >= state["until"]:
        client.client_info = {**info, KEY: {**state, "status": "archived" if answer == "archived" else "offline",
                                          "reason": answer or "timeout"}}


async def _check(db, key, now, may_ask):
    room = office_room()
    task = await db.get(Task, (room, key), with_for_update={"skip_locked": True})
    if (not task or task.status != "in_progress" or not task.lease_holder
            or is_self_pickup(task.project)  # the watchdog frees the card once the lease is over
            or task.pending_handoff_to or task.recovery_hold or owner_wait(task)
            or area_of(task, load_rules()) != PERSONAL
            or any(isinstance(ref, dict) and ref.get("kind") == "jira" for ref in task.refs or ())):
        return False
    policy = await pm_owner_choice.policy_for(db, task)
    if policy and (policy.get("manual") or not policy.get("trusted")):
        return False
    client = await _binding(db, task)
    if not client:
        return False
    info = client.client_info or {}
    reg, seen = await _pulse(db, client)
    if seen > now or task.last_progress_at and task.last_progress_at > now - SILENT:
        return False
    lost = detached(info, client.epoch, seen) or reg and reg.status in ("offline", "disabled")
    check_at = _check_at(client, seen)
    if not lost and now < check_at:
        return False
    label = (await attention_map(db, [task], now))[room, key]
    if (label.owner_paused or label.state not in ("in_progress", "stale_progress", "lease_expired")
            or await under_review(db, task) or await attestation_for(db, room, key)):
        return False
    if (info.get(KEY) or {}).get("status") == "waiting" and (info.get(KEY) or {}).get("epoch") == client.epoch:
        return False
    if lost or now >= check_at + (HISTORY - SILENT):
        # The existing 087 recovery loop re-arms the original delivery after a safe return.
        await recover(db, task, label, now, disconnected=True)
        return False
    if not may_ask or reg and reg.status in ("sleeping", "quota"):
        return False
    return await _ask(db, client, reg, seen, now, key)


async def _ask(db, client, reg, seen, now, key=None):
    room = office_room()
    info = client.client_info or {}
    if not is_executor(client.principal, None) or client.principal.casefold() in {"dima", "human", "owner", "unknown", "default"}:
        return False
    manager = _manager(info, reg)
    session = info.get("session") or client.label
    if (not manager or not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", session)
            or session.casefold() in rights_names()):
        return False
    previous = info.get(KEY) or {}
    if previous.get("epoch") == client.epoch and previous.get("seen") == seen.isoformat():
        return False
    digest = sha256(f"{client.instance_id}:{client.epoch}:{seen.isoformat()}".encode()).hexdigest()
    body = (f"Сессия {session} ещё доступна? Если она в архиве, не будите её и ответьте archived. "
            "Иначе один раз попробуйте восстановить связь. Если не получилось, ответьте unreachable. "
            "Ответьте точным словом через in_reply_to. Возврат подтвердит новый сигнал самой сессии.")
    msg = await add_message(db, room=room, task_id=key, message_id="presence-" + digest,
                            from_agent="watchdog", to_agent=manager, body=body,
                            status="request" if key else "question")
    client.client_info = {**info, KEY: {"epoch": client.epoch, "seen": seen.isoformat(), "status": "waiting",
                                      "manager": manager, "request": msg.message_id, "message": msg.id,
                                      "until": (now + SILENT).isoformat()}}
    return True


def _has_work():
    # Taskless polling must never bypass a pause, review, owner wait or a live task binding.
    return exists().where(
        Task.room == office_room(), Task.status.not_in(FINAL_STATUSES),
        Task.lease_holder == Instance.principal,
        or_(Task.holder_instance == Instance.instance_id,
            and_(Task.holder_instance.is_(None), Task.holder_session.is_not(None),
                 Task.holder_session == Instance.client_info["session"].as_string())))


async def _idle(db, now, limit):
    if limit <= 0:
        return 0
    earliest = now - REPORT_INTERVAL - SYNC_GRACE - (HISTORY - SILENT)
    query = (select(Instance).join(Reg, Reg.executor_id == Instance.instance_id)
             .where(Reg.epoch == Instance.epoch, Reg.principal == Instance.principal,
                    Reg.status.in_(("enrolling", "ready", "busy")),
                    Reg.last_seen_at <= now - SILENT, Instance.last_seen_at <= now - SILENT,
                    or_(Reg.last_seen_at > earliest, Instance.last_seen_at > earliest),
                    ~_has_work()).order_by(Instance.instance_id).with_for_update(of=Instance, skip_locked=True))
    asked = 0
    for client in await db.scalars(query):
        reg, seen = await _pulse(db, client)
        check_at = _check_at(client, seen)
        if (not reg or reg.status not in ("enrolling", "ready", "busy")
                or not check_at <= now < check_at + (HISTORY - SILENT)
                or detached(client.client_info or {}, client.epoch, seen)):
            continue
        if await _ask(db, client, reg, seen, now):
            asked += 1
            if asked == limit:
                break
    return asked


async def check_presence(now: datetime | None = None) -> int:
    """Evaluate outstanding manager replies even if the original task has already moved."""
    now = now or utc_naive_now()
    async with get_session() as db:
        waiting = select(Instance).where(Instance.client_info[KEY]["status"].as_string() == "waiting")
        for client in await db.scalars(waiting.with_for_update(skip_locked=True)):
            await _answer(db, client, now)
        keys = list(await db.scalars(select(Task.task_id).where(
                Task.room == office_room(), Task.status == "in_progress", Task.lease_holder.is_not(None),
                Task.holder_instance.is_not(None) | Task.holder_session.is_not(None)).order_by(Task.task_id)))
    requests = 0
    for key in keys:
        try:
            async with get_session() as db:
                if await _check(db, key, now, requests < MAX_REQUESTS):
                    requests += 1
        except Exception:
            log.exception("PM presence reconciliation failed")
    async with get_session() as db:
        requests += await _idle(db, now, MAX_REQUESTS - requests)
    return requests
