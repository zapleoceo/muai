"""Правила аренды задачи над уже заблокированной строкой: захват/продление/rebind/takeover,
проверка живой аренды (principal × instance × epoch × fencing), снятие ожидания держателя."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal

from vera_shared import flags
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.lease_instances import LeaseIdentity, resolve_instance
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.personal import same_agent
from vera_shared.room.task_errors import StaleLease, TaskBusy, TaskNotFound
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.policy import SOURCE_CONFIRMED, SOURCE_UNCERTAIN_PREFIX

RELEASE_STATUSES = ("open", "done", "blocked")
HELD_STATUSES = ("in_progress", "blocked")
INSTANCE_REQUIRED_ENV = "ROOM_LEASE_INSTANCE_REQUIRED"
ClaimOutcome = Literal["claimed", "heartbeat", "rebind", "takeover"]


def _unconfirmed_voice(refs: list[dict[str, Any]] | None) -> bool:
    marks = {r.get("ref") for r in refs or []}
    return (SOURCE_CONFIRMED not in marks
            and any(isinstance(mark, str) and mark.startswith(SOURCE_UNCERTAIN_PREFIX)
                    for mark in marks))


def clear_holder_wait(row: RoomTaskRow) -> datetime | None:
    """Снимает только ожидание держателя; ожидание владельца может снять лишь владелец (S3).
    Возвращает снятый срок."""
    if owner_wait(row):
        return None
    until, row.waiting_until, row.waiting_reason = row.waiting_until, None, None
    row.waiting_decision_owner = None
    return until


def ended_wait(until: datetime | None, now: datetime) -> dict[str, str]:
    """Отчёт снял ожидание раньше срока: держатель узнаёт об этом из ответа, а не от сторожа."""
    if until is None or until <= now:
        return {}
    return {"wait_hint": f"Запись сняла ожидание до {until:%Y-%m-%d %H:%M} UTC. "
                         "Если ждёте дальше, поставьте его снова."}


def _instance_of(identity: LeaseIdentity | None) -> str | None:
    return identity.instance_id if identity else None


def _same_principal_mode(row: RoomTaskRow, identity: LeaseIdentity | None,
                         takeover: bool) -> ClaimOutcome:
    """Живая аренда того же principal: продление, rebind своей прошлой эпохи или takeover."""
    if row.holder_instance == _instance_of(identity):
        if identity is None or row.holder_epoch == identity.epoch:
            return "heartbeat"
        return "rebind"
    if takeover and identity is not None:
        return "takeover"
    raise TaskBusy(f"task {row.task_id!r} is held by another instance of {row.lease_holder} "
                   f"({row.holder_instance or 'legacy'}) until {row.lease_until.isoformat()}Z; "
                   "a lost instance's lease is taken with takeover=true")


def renewal_note(row: RoomTaskRow, now: datetime, *, session: str | None = None,
                 account: str | None = None) -> dict[str, Any] | None:
    """Продление остаётся в журнале, только если меняет учёт работы; пустое — None."""
    note: dict[str, Any] = {}
    if session and session != row.holder_session or account and account != row.holder_account:
        note["holder_changed"] = True
    if (row.waiting_until and row.waiting_until <= now
            and (row.holder_seen_at is None or row.holder_seen_at < row.waiting_until)):
        note["wait_over"] = True
    return note or None


def apply_claim(row: RoomTaskRow, *, agent: str, now: datetime, lease_seconds: int,
                session: str | None, account: str | None,
                identity: LeaseIdentity | None = None,
                takeover: bool = False) -> ClaimOutcome:
    """Захват, продление, rebind или takeover под блокировкой строки.

    Продление меняет только поля аренды (S1). Новая аренда: open -> in_progress,
    blocked остаётся blocked, ожидание владельца не трогается (S2). rebind/takeover
    растят fencing и переносят аренду на (instance, epoch), не трогая статус и ожидания."""
    live = bool(row.lease_holder and row.lease_until and row.lease_until > now)
    if live and not same_agent(row.lease_holder, agent):
        raise TaskBusy(f"task {row.task_id!r} is held by {row.lease_holder} "
                       f"until {row.lease_until.isoformat()}Z")
    outcome: ClaimOutcome = (_same_principal_mode(row, identity, takeover) if live
                             else "claimed")
    if outcome == "heartbeat":
        row.lease_holder = agent  # an older `hub/X` lease continues under X
        row.holder_session = session or row.holder_session
        row.holder_account = account or row.holder_account
    else:
        row.fencing_token = (row.fencing_token or 0) + 1
        row.lease_holder = agent
        row.holder_instance = _instance_of(identity)
        row.holder_epoch = identity.epoch if identity else None
        row.holder_session, row.holder_account = session, account
    if outcome == "claimed":
        clear_holder_wait(row)
        row.pending_handoff_to = None
        if row.status == "open":
            row.status = "in_progress"
    row.lease_until = now + timedelta(seconds=lease_seconds)
    row.updated_at = row.holder_seen_at = now
    return outcome


def claim_event(outcome: ClaimOutcome) -> str:
    """takeover пишется как rebind: в журнале один вид смены экземпляра, режим — в data."""
    return "rebind" if outcome == "takeover" else outcome


def instance_required(agent: str) -> bool:
    """Канарейка: перечисленным principal старый режим без instance закрыт."""
    raw = flags.text(INSTANCE_REQUIRED_ENV)
    return agent in {p.strip() for p in raw.split(",") if p.strip()}


def require_instance_if_canary(agent: str, identity: LeaseIdentity | None) -> None:
    if identity is None and instance_required(agent):
        raise TaskBusy(f"{agent} must claim with an instance: call room_instance_hello "
                       "and pass instance=<handle>")


def _require_lease(row: RoomTaskRow | None, room: str, task_id: str, agent: str,
                   fencing_token: int, identity: LeaseIdentity | None = None) -> RoomTaskRow:
    if row is None:
        raise TaskNotFound(room, task_id)
    now = utc_naive_now()  # зовётся уже под блокировкой строки
    if (not same_agent(row.lease_holder, agent) or row.fencing_token != fencing_token
            or row.lease_until is None or row.lease_until <= now):
        raise StaleLease(f"no live lease on {task_id!r} for {agent} with fencing_token "
                         f"{fencing_token} (current {row.fencing_token})")
    if (row.holder_instance != _instance_of(identity)
            or (identity is not None and row.holder_epoch != identity.epoch)):
        raise StaleLease(f"lease on {task_id!r} belongs to another instance or epoch of "
                         f"{agent}; re-claim with your current instance to rebind")
    return row


async def held_row(s: Any, room: str, task_id: str, agent: str, fencing_token: int,
                   instance: str | None) -> RoomTaskRow:
    """Строка под блокировкой с живой арендой именно этого (principal, instance, epoch)."""
    identity = await resolve_instance(s, agent, instance)
    return _require_lease(await _locked(s, room, task_id), room, task_id, agent,
                          fencing_token, identity)
