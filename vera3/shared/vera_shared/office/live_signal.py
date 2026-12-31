"""The automatic signal of the client program: which session, its state, the time. No content of the work."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import ColumnElement, func, select, text

from vera_shared.db.engine import get_session
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.timeutil import utc_naive_now

KEY = "_signal"
WORKING, FREE, CLOSED = "working", "free", "closed"
STATES = frozenset({WORKING, FREE, CLOSED})
BEAT_S = 30
#: Three beats in a row must be lost: one slow answer or a Wi-Fi change is not a lost session.
TTL_S = 3 * BEAT_S
_TTL = timedelta(seconds=TTL_S)


class Signal(NamedTuple):
    state: str
    beat: datetime

    def fresh(self, now: datetime) -> bool:
        return self.state != CLOSED and now < self.beat + _TTL

    @property
    def silent_from(self) -> datetime:
        """Only contact after this moment proves that the session is there without its signal."""
        return self.beat if self.state == CLOSED else self.beat + _TTL


def signal_of(info: Mapping[str, Any] | None) -> Signal | None:
    mark = (info or {}).get(KEY)
    try:
        beat = datetime.fromisoformat(mark["beat"])
        return Signal(mark["state"], beat) if mark["state"] in STATES and beat.tzinfo is None else None
    except (KeyError, TypeError, ValueError):
        return None


def gone(info: Mapping[str, Any] | None, seen: datetime, now: datetime) -> bool:
    """The program closed or stopped signalling, and the session has not called since."""
    signal = signal_of(info)
    return signal is not None and not signal.fresh(now) and seen <= signal.silent_from


def last_heard(info: Mapping[str, Any] | None, seen: datetime) -> datetime:
    """Long work without Office calls is not silence."""
    signal = signal_of(info)
    return max(seen, signal.beat) if signal else seen


def beat_column() -> ColumnElement[str]:
    """ISO time of the last signal, empty without one. Compare it with `cut.isoformat()`."""
    return func.coalesce(Instance.client_info[KEY]["beat"].as_string(), "")


async def record(states: Mapping[str, str], principal: str) -> None:
    """Save the signals of this principal's own instances. The screens are woken only when a state changes.

    A key is `<instance_id>~<sha256 of the handle's secret>`. Every epoch has its own secret, so a program that
    holds a replaced handle can no longer move the mark, and an id seen elsewhere is not enough to do it."""
    from vera_shared.office.machine_leads import expire_before_contact, release

    async with get_session() as db:
        rows = list(await db.scalars(select(Instance).where(
            Instance.principal == principal, Instance.instance_id.in_({key.partition("~")[0] for key in states}))
                                     .order_by(Instance.instance_id).with_for_update()))
        now, changed = utc_naive_now(), False
        for row in rows:
            if (state := states.get(f"{row.instance_id}~{row.secret_sha256}")) is None:
                continue
            before = signal_of(row.client_info)
            if state == CLOSED:
                release(row)
            else:
                await expire_before_contact(db, row, now)
            changed |= before is None or before.state != state or before.state != CLOSED and not before.fresh(now)
            row.client_info = {**(row.client_info or {}), KEY: {"state": state, "beat": now.isoformat()}}
        if changed and db.get_bind().dialect.name == "postgresql":
            await db.execute(text("SELECT pg_notify('console_live', 'presence')"))
        await db.commit()


__all__ = ["BEAT_S", "CLOSED", "FREE", "KEY", "STATES", "TTL_S", "WORKING", "Signal", "beat_column", "gone",
           "last_heard", "record", "signal_of"]
