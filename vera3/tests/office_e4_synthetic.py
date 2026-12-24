"""Синтетика E4 для тестов (Dot room #8903): готовый исполнитель, допуск и правило,
задача канареечного проекта, офер боевого прохода, accept с заглушкой доступа. Сессия
передаётся явно (`db` — get_session), поэтому одни сценарии идут и на SQLite, и на PG."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select


class SyntheticAccess:
    """Заглушка доверенной проверки: доступ к office подтверждён всем."""

    async def verified(self, executor_id: str, epoch: int, now: datetime, *,
                       session: object = None) -> frozenset[str]:
        return frozenset({"office"})

    async def proven(self, epochs: dict[str, int], now: datetime) -> dict[str, frozenset[str]]:
        return dict.fromkeys(epochs, frozenset({"office"}))


def router():
    from vera_shared.office.dispatch.route_adapter import SolRouter
    from vera_shared.office.registry.directory import (
        PgExecutorDirectory,
        PgExecutorIndex,
    )
    from vera_shared.office.routing.pg_policy import GrantPolicy, PgRulesSource

    return SolRouter(room="main", projects=None, policy=GrantPolicy(PgExecutorIndex()),
                     rules=PgRulesSource(), directory=PgExecutorDirectory(SyntheticAccess()))


async def ready_executor(principal: str = "claude", max_parallel: int = 1,
                         **registration) -> str:
    """registration: what room_executor_register would store (session, client_info)."""
    from vera_shared.office.registry import enrollment, probing
    from vera_shared.room.lease_instances import register_instance

    handle = (await register_instance(principal=principal, **registration))["instance"]
    await enrollment.office_hello(principal, handle, enrollment.HelloClaim(
        "claude-code", "acer", None, ("Office",), max_parallel))
    probe = (await probing.office_wait(principal, handle))["probes"][0]
    await probing.office_probe_result(principal, handle, probe["probe_id"], probe["challenge"])
    return handle


async def set_policy(db, principals: list[str]) -> None:
    from vera_shared.db.models_office_routing import OfficeRoutingRuleRow
    from vera_shared.office.routing.grants_service import set_project_grants

    await set_project_grants(room="main", project="Office", principals=principals,
                             changed_by="test", reason="синтетика E4")
    async with db() as s:
        s.add(OfficeRoutingRuleRow(version=1, task_type="default", candidates=["primary"],
                                   changed_by="test", reason="синтетика E4"))
        await s.commit()


async def open_task(db, task_id: str) -> None:
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.timeutil import utc_naive_now

    async with db() as s:
        s.add(RoomTaskRow(room="main", task_id=task_id, created_by="dima", status="open",
                          fencing_token=0, paths=[], project="Office", auto_pickup=True,
                          created_at=utc_naive_now() - timedelta(seconds=1)))
        await s.commit()


async def offered(db, task_id: str, *, send: bool = True):
    """Офер раунда 1 боевого прохода (send=False — только прочитать выданный)."""
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.office.dispatch import live

    if send:
        assert await live.offer_due(router(), "main", task_id) == 1
    async with db() as s:
        return (await s.execute(select(OfficeOfferRow).where(
            OfficeOfferRow.task_id == task_id, OfficeOfferRow.round == 1))).scalar_one()


async def accept_offer(handle: str, offer, principal: str = "claude",
                       epoch: int | None = None):
    from vera_shared.office.dispatch.accept import office_accept

    return await office_accept(principal, handle, offer.offer_id,
                               epoch if epoch is not None else offer.offer_epoch,
                               access=SyntheticAccess())


async def outcome(coro):
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001 — гонка: считаем исходы, не тип первого
        return exc
