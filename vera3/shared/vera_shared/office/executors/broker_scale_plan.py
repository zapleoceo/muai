"""Решение расчёта числа прогонов (broker_scale.py): сколько новых прогонов у исполнителя сейчас.

Чего не знаем, то запрещает: новый прогон — только если известны и оставляют место все четыре
предела (потолок сервера, ёмкость брокера, ресурсы сервера, лимиты подписки)."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from vera_shared.office.executors.broker_port import BrokerCapacity
from vera_shared.office.executors.broker_quota import (
    CAPACITY_FRESH,
    QuotaUser,
    quota_room,
    quota_view,
    shares_quota,
)
from vera_shared.office.executors.broker_reservations import Load
from vera_shared.office.executors.broker_scale_host import HostView, host_room
from vera_shared.office.executors.broker_scale_settings import ScaleSettings


@dataclass(frozen=True)
class ScalePlan:
    #: сколько прогонов может идти у исполнителя сейчас (идущие плюс новые)
    limit: int
    new: int
    reasons: tuple[str, ...]
    #: False — часть сведений неизвестна, и новых прогонов нет поэтому
    known: bool

    def text(self) -> str:
        how = "" if self.known else " (сведений не хватает)"
        return f"N={self.limit}, новых {self.new}{how}: " + "; ".join(self.reasons)


class Scaled(QuotaUser, Protocol):
    """Что расчёт читает у исполнителя (BrokerExecutor)."""
    @property
    def principal(self) -> str: ...

    @property
    def static_parallel(self) -> int: ...

    @property
    def active(self) -> int: ...

    @property
    def last_capacity(self) -> BrokerCapacity | None: ...


def plan_for(me: Scaled, everyone: Iterable[Scaled], host: HostView | None, load: Load | None,
             settings: ScaleSettings, now: datetime, *, own: str | None = None) -> ScalePlan:
    """load None — занятые места не прочитаны. own — прогон ставится взамен резерва своей же
    карточки, записанного на этого принципала: место на сервере он вернёт всегда, долю подписки —
    только если это та же подписка."""
    peers = list(everyone)
    if me not in peers:
        peers.append(me)
    by_name = {p.principal: p for p in peers}
    same = [p for p in peers if shares_quota(me, p, now)]

    def mine(principal: str) -> bool:
        # исполнителя убрали из настройки: чья это подписка, неизвестно, и резерв держат все
        return shares_quota(me, by_name.get(principal, me), now)

    held = list(load.held) if load is not None else []
    if own in held:
        held.remove(own)
    view = quota_view(me, peers, now)
    unseen = [p for p, at in (load.finished if load is not None else ())
              if view.measured_at is not None and at > view.measured_at and mine(p)]
    on_host = max(len(held), sum(p.active for p in peers))
    on_account = max(sum(map(mine, held)), sum(p.active for p in same)) + len(unseen)

    cap, cap_at = me.last_capacity, me.capacity_at
    if cap_at is None or now - cap_at > CAPACITY_FRESH:
        cap = None
    by_host, host_why = host_room(host, on_host, settings)
    by_quota, quota_why = quota_room(view, on_account, settings.run_quota)
    rooms = [None if load is None else settings.max_total - on_host,
             None if cap is None else cap.free if cap.enabled else 0, by_host, by_quota]
    reasons = (
        "занятые места не прочитаны" if load is None
        else f"потолок {settings.max_total} на сервер, занято {on_host}",
        "брокер: свежей ёмкости нет" if cap is None
        else f"брокер: слотов {cap.slots}, свободно {cap.free}"
             + ("" if cap.enabled else ", профиль выключен"),
        host_why, quota_why)
    known = [room for room in rooms if room is not None]
    new = max(0, min(known)) if len(known) == len(rooms) else 0
    return ScalePlan(me.active + new, new, reasons, len(known) == len(rooms))
