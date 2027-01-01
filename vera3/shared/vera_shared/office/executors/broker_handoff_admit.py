"""Проверки получателя ручной передачи под блокировкой строки (`Admit` для `handoff.accept`):
готовность, запас лимита, доступ к проекту, место и модель — те же, что у офера брокера."""
from __future__ import annotations

from datetime import UTC
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import delivered, pm_access
from vera_shared.office.dispatch.accept import _check_eligible
from vera_shared.office.executors.broker_marks import CLAIMED_MODEL
from vera_shared.office.executors.broker_model import AstraUnavailable, ModelsBusy
from vera_shared.office.executors.broker_model_gate import ModelGate
from vera_shared.office.executors.broker_reservations import Admission
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.pick import reserve
from vera_shared.office.pick.rank import limits_exhausted
from vera_shared.office.ports.executor import NotAllowed
from vera_shared.office.ports.executor_directory import ProjectAccess
from vera_shared.office.registry import registry_repo
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.policy_lock import hold_policy
from vera_shared.office.routing.project_key import access_key_or_none
from vera_shared.room import handoff
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.room.queue_checks import _deps_done
from vera_shared.timeutil import utc_naive_now


class NotReady(handoff.HandoffError):
    """Исполнитель ещё не ответил на пробу: предложение ждёт следующего такта."""


def admission_check(principal: str, access: ProjectAccess, room: Admission,
                    gate: ModelGate | None) -> handoff.Admit:
    async def admit(s: AsyncSession, row: RoomTaskRow,
                    ident: LeaseIdentity | None) -> dict[str, Any]:
        if ident is None:
            raise NotReady("нет экземпляра исполнителя")
        if row.status == "blocked":
            raise handoff.HandoffError("карточка заблокирована")
        if not await _deps_done(s, row):
            raise handoff.HandoffError("карточка ждёт другие карточки")
        if (await pickup_returns(s, row.room, row.task_id)).submitted:
            raise handoff.HandoffError("работа по карточке уже сдана")
        await hold_policy(s, exclusive=False)
        executor = await registry_repo.executor_for_update(s, ident.instance_id)
        now = utc_naive_now()
        if executor is None:
            raise NotReady("экземпляра исполнителя нет в реестре")
        at = now.replace(tzinfo=UTC)
        keep = (await reserve.current(s)).percent
        if limits_exhausted(executor.quota_state, executor.limits or (), at, keep):
            raise handoff.HandoffError(
                f"quota_reserve: остаток лимита подписки меньше резерва {keep:g}%")
        project = access_key_or_none(row.project)
        grant = await policy_repo.current_grant(s, row.room, project) if project else None
        verified = await access.verified(ident.instance_id, ident.epoch, at, session=s)
        if (not pm_access.is_server(principal) or principal not in policy_repo.principals_of(grant)
                or project not in {access_key_or_none(p) for p in verified}):
            raise handoff.HandoffError(
                f"project_access_required: нет доступа исполнителя к проекту {row.project}")
        if executor.status != "ready":
            raise NotReady("исполнитель ещё не готов")
        if not room.admits(None):
            raise handoff.HandoffError("на сервере нет места новому прогону")
        try:
            await _check_eligible(s, row, executor, principal, ident, now, access)
            model = await gate.reserve(s, row) if gate is not None else None
        except NotAllowed as exc:
            raise handoff.HandoffError(f"допуск не подтверждён: {exc}") from exc
        except (ModelsBusy, AstraUnavailable) as exc:
            raise handoff.HandoffError(f"модель: {exc}") from exc
        data: dict[str, Any] = {"via": "broker_handoff", **await delivered.before_pickup(s, row, now),
                **({CLAIMED_MODEL: model} if model else {})}
        # прогон продолжают очередь и проверка CI: без автоподбора он встал бы после возврата
        if not row.auto_pickup:
            row.auto_pickup = True
            data["auto_pickup_enabled"] = True
        return data
    return admit
