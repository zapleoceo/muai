"""Законное ожидание внешнего события: до срока задача не считается зависшей."""
from __future__ import annotations

from dataclasses import asdict
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.batch_claims import keep_waiting
from vera_shared.room.ci_wait import CiCheck, pin
from vera_shared.room.executor_capacity import quota_only
from vera_shared.room.owner_block import OWNER_LABELS, OwnerBlock, owner_wait
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import clean_decision_owner
from vera_shared.room.task_lease import held_row
from vera_shared.room.task_lifecycle import release_held
from vera_shared.room.task_view import task_dict
from vera_shared.room.wait_link import claim_target, has_mark, wait_hint
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

MIN_WAIT_S, MAX_WAIT_S = 60, 7 * 86_400
NO_CI = ("GitHub не назвал текущий SHA этого PR, проверка к ожиданию не привязана: оно кончится только по сроку. "
         "Проверьте номер PR и поставьте ожидание ещё раз.")


def check_wait(until_seconds: int, reason: str, decision_owner: str | None, ci: dict[str, Any] | None) -> None:
    """Что видно без карточки. Зовут до обращения к GitHub."""
    if not MIN_WAIT_S <= until_seconds <= MAX_WAIT_S:
        raise ValueError(f"until_seconds must be {MIN_WAIT_S}..{MAX_WAIT_S}")
    if ci and (clean_decision_owner(decision_owner) or has_mark(reason)):
        raise ValueError("a wait ends with one event: ci excludes decision_owner and the marks in reason")
    if ci and quota_only(reason):  # an unpinned check leaves only the text, and recovery would read it as a quota
        raise ValueError("a wait ends with one event: ci excludes a quota-only reason, name the check instead")


async def pin_for_holder(*, room: str, task_id: str, agent: str, fencing_token: int, instance: str | None,
                         text: str, ci: dict[str, Any]) -> CiCheck | None:
    """GitHub may take seconds, so it answers outside the lock, and only to the holder.
    text: everything the agent said in this call. A late holder may be refused here, and only it stays in history."""
    async with get_session() as s:
        await held_row(s, room, task_id, agent, fencing_token, instance, text=text)
        await s.rollback()
    return await pin(**ci)


async def wait(*, room: str, task_id: str, agent: str, fencing_token: int,
               until_seconds: int, reason: str,
               decision_owner: str | None = None, instance: str | None = None,
               ci: dict[str, Any] | None = None) -> dict[str, Any]:
    """`ci` is `repo`, `pr`, `check` and an optional `head_sha`, which is only compared with GitHub."""
    check_wait(until_seconds, reason, decision_owner, ci)
    check = await pin_for_holder(room=room, task_id=task_id, agent=agent, fencing_token=fencing_token,
                                 instance=instance, text=reason, ci=ci) if ci else None
    async with get_session() as s:
        row = await held_row(s, room, task_id, agent, fencing_token, instance, text=reason)
        return await wait_held(s, row, until_seconds=until_seconds, reason=reason, decision_owner=decision_owner,
                               ci=bool(ci), check=check)


async def wait_held(s: AsyncSession, row: RoomTaskRow, *, until_seconds: int, reason: str,
                    decision_owner: str | None = None, ci: bool = False,
                    check: CiCheck | None = None) -> dict[str, Any]:
    """Строку заблокировал и сверил `held_row`. ci: просили проверку, check: её назвал GitHub."""
    owner = clean_decision_owner(decision_owner)
    target = claim_target(reason)
    if target:
        from vera_shared.room.claim_wait import validate_target

        if ci or owner:
            raise ValueError("claimed requires a single wait condition")
        await validate_target(s, row, target)
        reason = f"claimed={target}"
    if not ci and not owner and not has_mark(reason) and row.auto_pickup and quota_only(reason):
        # The current holder is the only party that may cooperatively release this live lease.
        result = await release_held(s, row, status="open", executor_quota_seconds=until_seconds,
                                    pause_self=reason.strip().casefold() in {"executor_quota", "the limit of the session"})
        return {**result, "wait_hint": (
            "Лимит относится к исполнителю; прежнее ожидание задачи сохранено." if result.get("waiting_until") else
            "Лимит относится к исполнителю; карточка возвращена в очередь.")}
    if await attestation_for(s, row.room, row.task_id):
        raise ValueError("attested task permits only receipt completion")
    if owner_wait(row) and owner not in OWNER_LABELS:
        raise OwnerBlock(f"wait: task {row.task_id!r} has an owner wait; "
                         "a holder wait must not replace it")
    now = utc_naive_now()
    await keep_waiting(s, row, now)  # before the mark: the session turns to its other cards now
    row.waiting_until, row.waiting_reason = now + timedelta(seconds=until_seconds), reason
    row.waiting_decision_owner = owner
    row.updated_at = now
    await record_event(s, room=row.room, task_id=row.task_id, kind="waiting", agent=row.lease_holder, at=now,
                       session=row.holder_session, account=row.holder_account,
                       fencing_token=row.fencing_token, text=reason,
                       data={"until_seconds": until_seconds,
                             **({"await_claim": target} if target else {}),
                             **({"decision_owner": owner} if owner else {}),
                             **({"ci": asdict(check)} if check else {})})
    await s.refresh(row)
    hint = (None if check else NO_CI) if ci else await wait_hint(s, row)
    return {**task_dict(row), **({"wait_ci": asdict(check)} if check else {}),
            **({"wait_hint": hint} if hint else {})}
