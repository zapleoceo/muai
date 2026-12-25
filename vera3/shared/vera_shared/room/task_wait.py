"""Законное ожидание внешнего события: до срока задача не считается зависшей."""
from __future__ import annotations

from dataclasses import asdict
from datetime import timedelta
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.office.batch_claims import keep_waiting
from vera_shared.room.ci_wait import pin
from vera_shared.room.executor_capacity import quota_only
from vera_shared.room.owner_block import OWNER_LABELS, OwnerBlock, owner_wait
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import clean_decision_owner
from vera_shared.room.task_lease import held_row
from vera_shared.room.tasks import task_dict
from vera_shared.room.wait_link import has_mark, wait_hint
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

MIN_WAIT_S, MAX_WAIT_S = 60, 7 * 86_400
NO_CI = ("GitHub не назвал текущий SHA этого PR, проверка к ожиданию не привязана: оно кончится только по сроку. "
         "Проверьте номер PR и поставьте ожидание ещё раз.")


async def wait(*, room: str, task_id: str, agent: str, fencing_token: int,
               until_seconds: int, reason: str,
               decision_owner: str | None = None, instance: str | None = None,
               ci: dict[str, Any] | None = None) -> dict[str, Any]:
    """`ci` is `repo`, `pr`, `check` and an optional `head_sha`, which is only compared with GitHub."""
    if not MIN_WAIT_S <= until_seconds <= MAX_WAIT_S:
        raise ValueError(f"until_seconds must be {MIN_WAIT_S}..{MAX_WAIT_S}")
    owner = clean_decision_owner(decision_owner)
    if ci and (owner or has_mark(reason)):
        raise ValueError("a wait ends with one event: ci excludes decision_owner and the marks in reason")
    if ci and quota_only(reason):  # an unpinned check leaves only the text, and recovery would read it as a quota
        raise ValueError("a wait ends with one event: ci excludes a quota-only reason, name the check instead")
    transferable_quota = False
    if not ci and not owner and not has_mark(reason) and quota_only(reason):
        async with get_session() as s:
            row = await held_row(s, room, task_id, agent, fencing_token, instance, text=reason)
            transferable_quota = row.auto_pickup
    if transferable_quota:
        # The current holder is the only party that may cooperatively release
        # this live lease; the existing release gate checks its fence.
        from vera_shared.room.task_lifecycle import release

        result = await release(room=room, task_id=task_id, agent=agent, fencing_token=fencing_token,
                               status="open", instance=instance,
                               executor_quota_seconds=until_seconds,
                               pause_self=reason.strip().casefold() in {"executor_quota", "the limit of the session"})
        hint = ("Лимит относится к исполнителю; прежнее ожидание задачи сохранено."
                if result.get("waiting_until") else
                "Лимит относится к исполнителю; карточка возвращена в очередь.")
        return {**result, "wait_hint": hint}
    check = None
    if ci:  # GitHub may take seconds, so it answers outside the lock, and only to the holder
        async with get_session() as s:
            await held_row(s, room, task_id, agent, fencing_token, instance, text=reason)
        check = await pin(**ci)
    async with get_session() as s:
        row = await held_row(s, room, task_id, agent, fencing_token, instance, text=reason)
        if await attestation_for(s, room, task_id):
            raise ValueError("attested task permits only receipt completion")
        if owner_wait(row) and owner not in OWNER_LABELS:
            raise OwnerBlock(f"wait: task {task_id!r} has an owner wait; "
                             "a holder wait must not replace it")
        now = utc_naive_now()
        await keep_waiting(s, row, now)  # before the mark: the session turns to its other cards now
        row.waiting_until, row.waiting_reason = now + timedelta(seconds=until_seconds), reason
        row.waiting_decision_owner = owner
        row.updated_at = now
        await record_event(s, room=room, task_id=task_id, kind="waiting", agent=agent,
                           session=row.holder_session, account=row.holder_account,
                           fencing_token=fencing_token, text=reason,
                           data={"until_seconds": until_seconds,
                                 **({"decision_owner": owner} if owner else {}),
                                 **({"ci": asdict(check)} if check else {})})
        await s.refresh(row)
        hint = (None if check else NO_CI) if ci else await wait_hint(s, row)
        return {**task_dict(row), **({"wait_ci": asdict(check)} if check else {}),
                **({"wait_hint": hint} if hint else {})}
