"""«Прогон сверен, закрыть»: выход для карточки, чей прогон брокера Офис довести не может.

Зовётся только со страницы владельца (`owner_post_gate`), инструмента MCP нет. Сам прогон
отсюда не отменяется: владелец сначала сверяет его у брокера, а запись закрывает постановку.
Статус карточки не меняется: blocked возвращают кнопкой «Продолжить», а свободная снова
предлагается исполнителям, в том числе прежнему."""
from __future__ import annotations

from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch.offers_repo import advance_epoch, dispatch_epoch, dispatch_row
from vera_shared.office.executors.broker_marks import CHECKED, open_mark, run_name, unfinished
from vera_shared.office.executors.broker_run_store import finish_run
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.room.owner_actions import FINAL_STATUSES, OWNER_AGENT, _clean_reason
from vera_shared.room.owner_block import BY_OWNER
from vera_shared.room.source_kind import HUMAN, current_source_kind
from vera_shared.room.task_events import record_event
from vera_shared.room.tasks import StaleLease, TaskBusy, TaskNotFound, _locked, task_dict
from vera_shared.timeutil import utc_naive_now


async def close_run_by_owner(*, room: str, task_id: str, reason: str,
                             expected_fencing_token: int, run_ended: bool = False,
                             actor: str = OWNER_AGENT) -> dict[str, Any]:
    """Пишет `checked` с причиной. Незакрытой постановки нет — без записи (changed=False).

    Прогон, конца которого Офис не видел, закрывается только с `run_ended`: у брокера дашборд
    спросить не может, а запись Офиса могла устареть, поэтому конец подтверждает владелец."""
    if VIA_MCP.get() or current_source_kind() not in (None, HUMAN):
        raise TaskBusy("only the owner closes a broker run, on the card page")
    reason = _clean_reason(reason)
    async with get_session() as s:
        row = await _locked(s, room, task_id)
        if row is None:
            raise TaskNotFound(room, task_id)
        if row.fencing_token != expected_fencing_token:
            raise StaleLease(f"fencing_token {expected_fencing_token} is stale "
                             f"(current {row.fencing_token})")
        if row.status in FINAL_STATUSES:
            raise TaskBusy(f"task {task_id!r} is already {row.status}")
        now = utc_naive_now()
        if row.lease_holder and row.lease_until and row.lease_until > now:
            raise TaskBusy(f"task {task_id!r} is held by {row.lease_holder}; "
                           "wait for the lease to end")
        mark = await open_mark(s, room, task_id)
        if mark is None or mark.data is None:
            return {**task_dict(row), "changed": False}
        run = mark.data["broker_run"]
        if unfinished(mark) and not run_ended:
            name = run["run_id"] if run.get("run_id") else f"с ключом {run['key']}"
            raise TaskBusy(
                f"По последней записи Офиса прогон {name} не закончен, а закрытие его не "
                "останавливает. Отмените прогон у брокера. Если у брокера он уже закончен, "
                "отменён или его там нет, отметьте это рядом с причиной и закройте ещё раз")
        row.updated_at = now
        await record_event(s, room=room, task_id=task_id, kind="progress", agent=OWNER_AGENT,
                           fencing_token=row.fencing_token,
                           text=f"{run_name(mark)} checked and closed by the owner: {reason}",
                           data={"by": BY_OWNER, "actor": actor, "reason": reason,
                                 "via": "dashboard", "run_ended": run_ended,
                                 "broker_run": {"state": CHECKED, "key": run["key"],
                                                "run_id": run.get("run_id"),
                                                "repo": run.get("repo"), "was": run["state"]}},
                           source_kind=HUMAN)
        await finish_run(s, run["key"], CHECKED)
        if row.status == "open" and await dispatch_epoch(s, room, task_id, create=False):
            # «Продолжить» свободную карточку не меняет: раунды начинаются заново здесь
            advance_epoch(await dispatch_row(s, room, task_id), now)
        await s.flush()  # refresh перечитывает строку
        await s.refresh(row)
        return {**task_dict(row), "changed": True}
