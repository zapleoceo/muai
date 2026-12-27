"""Правила аренды задачи над уже заблокированной строкой: захват/продление/rebind/takeover,
проверка живой аренды (principal × instance × epoch × fencing), снятие ожидания держателя."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import flags
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.late_renewal import is_late, regain, renew_late, same_instance
from vera_shared.room.late_text import keep_text
from vera_shared.room.lease_check import LeaseIdentity, resolve_instance
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.task_errors import LateRefused, StaleLease, TaskBusy, TaskNotFound
from vera_shared.room.task_status import IN_PROGRESS, OPEN
from vera_shared.room.task_store import _locked
from vera_shared.room.transitions import HANDOFF, By, drop_lease, give_lease, move
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.policy import SOURCE_CONFIRMED, SOURCE_UNCERTAIN_PREFIX

INSTANCE_REQUIRED_ENV = "ROOM_LEASE_INSTANCE_REQUIRED"
ClaimOutcome = Literal["claimed", "heartbeat", "renewed", "rebind", "takeover"]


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


def name_holder(row: RoomTaskRow) -> None:
    """`responsible` follows the card: a new holder replaces an earlier name. A name that already
    means this holder stays as written, so an assignment made by the owner or PM still matches."""
    mine = {name.casefold() for name in (row.holder_session, row.lease_holder) if name}
    if (row.responsible or "").casefold() not in mine:
        row.responsible = row.holder_session or row.lease_holder


def apply_claim(row: RoomTaskRow, *, agent: str, now: datetime, lease_seconds: int,
                session: str | None, account: str | None,
                identity: LeaseIdentity | None = None,
                takeover: bool = False) -> ClaimOutcome:
    """Захват, продление, rebind или takeover под блокировкой строки.

    Продление меняет только поля аренды (S1). Новая аренда: open -> in_progress,
    blocked остаётся blocked, ожидание владельца не трогается (S2). rebind/takeover
    растят fencing и переносят аренду на (instance, epoch), не трогая статус и ожидания.
    renewed: срок вышел, но карточку никто не взял, и её берёт тот же экземпляр. fencing прежний.
    Без экземпляра того же держателя не узнать, поэтому legacy получает новую аренду."""
    live = bool(row.lease_holder and row.lease_until and row.lease_until > now)
    if live and row.lease_holder != agent:
        raise TaskBusy(f"task {row.task_id!r} is held by {row.lease_holder} "
                       f"until {row.lease_until.isoformat()}Z")
    late = not live and identity is not None and row.lease_holder == agent and same_instance(row, identity)
    outcome: ClaimOutcome = (_same_principal_mode(row, identity, takeover) if live
                             else "renewed" if late else "claimed")
    until = now + timedelta(seconds=lease_seconds)
    if outcome in ("heartbeat", "renewed"):
        row.holder_session = session or row.holder_session
        row.holder_account = account or row.holder_account
    else:
        give_lease(row, agent, until=until, session=session, account=account,
                   instance=_instance_of(identity), epoch=identity.epoch if identity else None)
    if outcome in ("claimed", "takeover"):
        name_holder(row)
    if outcome in ("claimed", "renewed"):
        clear_holder_wait(row)
        drop_lease(row, HANDOFF)
        if row.status == OPEN:
            move(row, IN_PROGRESS, by=By.CLAIM)
    row.lease_until = until
    row.updated_at = row.holder_seen_at = now
    return outcome


def claim_event(outcome: ClaimOutcome) -> str:
    """takeover и renewed пишутся как rebind, режим — в data."""
    return "rebind" if outcome in ("takeover", "renewed") else outcome


def instance_required(agent: str) -> bool:
    """Канарейка: перечисленным principal старый режим без instance закрыт."""
    raw = flags.text(INSTANCE_REQUIRED_ENV)
    return agent in {p.strip() for p in raw.split(",") if p.strip()}


def require_instance_if_canary(agent: str, identity: LeaseIdentity | None) -> None:
    if identity is None and instance_required(agent):
        raise TaskBusy(f"{agent} must claim with an instance: call room_instance_hello "
                       "and pass instance=<handle>")


def _require_holder(row: RoomTaskRow, task_id: str, agent: str, fencing_token: int,
                    identity: LeaseIdentity | None) -> None:
    if row.lease_holder != agent or row.fencing_token != fencing_token:
        raise StaleLease(f"no lease on {task_id!r} for {agent} with fencing_token "
                         f"{fencing_token} (current {row.fencing_token})")
    if not same_instance(row, identity):
        raise StaleLease(f"lease on {task_id!r} belongs to another instance or epoch of "
                         f"{agent}; re-claim with your current instance to rebind")


async def require_lease(s: AsyncSession, row: RoomTaskRow | None, room: str, task_id: str, agent: str,
                        fencing_token: int, identity: LeaseIdentity | None = None, *,
                        renew: bool = True, files: bool = True, now: datetime | None = None) -> RoomTaskRow:
    """Строка уже заблокирована. Вышедший срок не мешает держателю, пока карточку никто не взял:
    запись проходит и продлевает аренду. renew=False: только сверка, живой ли срок.
    Кто зовёт с renew=True сам, до блокировки строки входит в барьер файлов."""
    if row is None:
        raise TaskNotFound(room, task_id)
    now = now or utc_naive_now()
    _require_holder(row, task_id, agent, fencing_token, identity)
    if row.lease_until is None or row.lease_until <= now:
        if not renew:
            raise StaleLease(f"lease on {task_id!r} for {agent} has expired")
        await renew_late(s, row, agent, now, files=files)
    return row


async def held_row(s: AsyncSession, room: str, task_id: str, agent: str, fencing_token: int,
                   instance: str | None, *, renew: bool = True, files: bool = True,
                   text: str | None = None) -> RoomTaskRow:
    """Строка под блокировкой с арендой именно этого (principal, instance, epoch).

    Зовут первым в транзакции. text: запись агента, при отказе опоздавшему она остаётся в истории.
    files=False: вызов сразу отпускает карточку, файлы она не займёт, и барьер не нужен."""
    from vera_shared.office import file_barrier

    identity = await resolve_instance(s, agent, instance)
    row = await _locked(s, room, task_id)
    now = utc_naive_now()  # one moment for both looks: a term that ends between them would skip the barrier
    late = renew and row is not None and row.fencing_token == fencing_token and is_late(row, now)
    if late and files and not await file_barrier.enter_now(s):
        await s.rollback()  # the barrier comes before every other lock, and nothing is written yet
        await file_barrier.enter(s)
        identity = await resolve_instance(s, agent, instance)
        row, now = await _locked(s, room, task_id), utc_naive_now()
    try:
        if late and row is not None and row.fencing_token == fencing_token and (
                reason := await regain(s, row, agent, identity, files=files)):
            raise LateRefused(f"lease on {task_id!r} expired and the card may not be continued: {reason}")
        return await require_lease(s, row, room, task_id, agent, fencing_token, identity, renew=renew,
                                   files=files, now=now)
    except LateRefused as exc:
        if kept := await keep_text(s, row, agent, text):
            raise LateRefused(f"{exc}{kept}") from None
        raise
