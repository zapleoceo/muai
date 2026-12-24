"""How many cards the subscription of a session can still carry above its reserve (docs/office-batches.md).

Read only: this runs under the lock of the file barrier. The lock of the broker admission is taken before that
one, never after it, so it must not be asked for here. The reckoning itself is `broker_quota`, one for all."""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from math import isfinite
from typing import Any, Literal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import pm_access
from vera_shared.office.executors.broker_account_store import read_broker_accounts
from vera_shared.office.executors.broker_port import BrokerAccount, BrokerQuotaWindow
from vera_shared.office.executors.broker_quota import (
    QUOTA_STALE,
    Login,
    QuotaView,
    quota_room,
    quota_view,
    shares_quota,
)
from vera_shared.office.executors.broker_reservations import CardKey, load_in
from vera_shared.office.executors.broker_scale import (
    MODE_ENV,
    RUN_QUOTA_ENV,
    parse_mode,
    parse_run_quota,
)

log = logging.getLogger(__name__)
Why = Literal["reserve", "unknown"]
RUNTIME = "aibroker-"  # of a server executor, its provider follows
_PROVIDERS = {"anthropic": "claude", "claude": "claude", "openai": "codex", "chatgpt": "codex", "codex": "codex"}
_FIVE_HOURS = re.compile(r"5[\s-]?h(ours?)?( limit)?")
_WEEK = re.compile(r"(week(ly)?|7[\s-]?d(ays?)?)( limit)?( · all models)?")


@dataclass(frozen=True)
class Left:
    """why: what keeps the number low. A single card is always allowed, the queue decides about it as before."""
    cards: int
    why: Why


ONE = Left(1, "unknown")


@dataclass(frozen=True)
class _Session:
    """A session by its own report, in the shape of `QuotaUser`."""
    login: Login
    last_account: BrokerAccount | None
    capacity_at: datetime


async def cards_left(s: AsyncSession, instance_id: str, first: CardKey) -> Left:
    """first: the card that is given anyway. It is part of the number, so its lease is not counted twice."""
    try:
        async with s.begin_nested():
            principal = await s.scalar(select(RoomLeaseInstanceRow.principal).where(
                RoomLeaseInstanceRow.instance_id == instance_id))
            count = _server if principal and pm_access.is_server(principal) else _own_report
            view, held = await count(s, instance_id, first, datetime.now(UTC))
            room, _ = quota_room(view, held, parse_run_quota(os.environ.get(RUN_QUOTA_ENV)))
    except Exception as exc:
        log.warning("batch without its quota: %s", type(exc).__name__)
        return ONE
    return ONE if room is None else Left(max(1, room), "reserve")


_UNKNOWN = QuotaView("unknown", {}, ""), 0


async def _server(s: AsyncSession, instance_id: str, first: CardKey, now: datetime) -> tuple[QuotaView, int]:
    """By the answers of the broker. Several names of one subscription share its windows and its runs."""
    if parse_mode(os.environ.get(MODE_ENV)) == "off":
        return _UNKNOWN  # nobody keeps the answers fresh
    accounts = await read_broker_accounts(s, now)
    me = next((one for one in accounts.values() if one.instance_id == instance_id), None)
    if me is None:
        return _UNKNOWN
    view = quota_view(me, accounts.values(), now)
    if view.measured_at is None:
        return view, 0
    load = await load_in(s, view.measured_at)
    runs = [who for card, who in load.cards.items() if card != first] + [who for who, _ in load.finished]
    return view, sum(shares_quota(me, accounts.get(who, me), now) for who in runs)


async def _own_report(s: AsyncSession, instance_id: str, first: CardKey, now: datetime) -> tuple[QuotaView, int]:
    """By the passports of the sessions themselves, of those that named the same provider and address."""
    row, inst = OfficeExecutorRow, RoomLeaseInstanceRow
    naive = now.replace(tzinfo=None)
    fresh = select(row).join(inst, and_(inst.instance_id == row.executor_id, inst.epoch == row.epoch)).where(
        row.limits_measured_at >= naive - QUOTA_STALE)
    mine = await s.scalar(fresh.where(row.executor_id == instance_id))
    key = _subscription(mine.account_provider, mine.account_label) if mine else None
    if mine is None or key is None:
        return _UNKNOWN
    same = [one for one in await s.scalars(fresh.where(
        func.lower(func.trim(row.account_label)) == mine.account_label.strip().lower()))
        if _subscription(one.account_provider, one.account_label) == key]
    if len({one.plan.strip().casefold() for one in same if one.plan}) > 1:
        return _UNKNOWN  # one address may have a personal and a team subscription
    sessions = {one.executor_id: _session(one, key, now) for one in same}
    view = quota_view(sessions[instance_id], sessions.values(), now)
    if view.measured_at is None:
        return view, 0
    return view, await _spending(s, key, first, naive, view.measured_at.replace(tzinfo=None))


def _subscription(provider: str | None, address: str | None) -> tuple[str, str] | None:
    """The address stays inside as a digest: it is only compared."""
    name = _PROVIDERS.get((provider or "").strip().casefold())
    address = (address or "").strip().lower()
    return (name, sha256(address.encode()).hexdigest()) if name and address else None


def _session(row: OfficeExecutorRow, key: tuple[str, str], now: datetime) -> _Session:
    windows = _windows(row.limits or ()) if row.limits_source == "get_usage" else None
    account = BrokerAccount(row.executor_id, quota_windows=windows, fingerprint=key[1]) if windows else None
    return _Session((key[0], row.executor_id), account, now)


def _windows(limits: Iterable[Any]) -> tuple[BrokerQuotaWindow, ...] | None:
    """A window of one model has no estimate of its own, so the fullest of them stands for the week.
    None: the report cannot be read, so nothing is known."""
    main: list[tuple[Literal["5h", "week"], float, str, str]] = []
    others = [0.0]
    for item in limits:
        label, used = str(item["window"]).strip().casefold(), item.get("percent_used")
        name: Literal["5h", "week"] | None = (
            "5h" if _FIVE_HOURS.fullmatch(label) else "week" if _WEEK.fullmatch(label) else None)
        known = isinstance(used, int | float) and isfinite(used) and 0 <= used <= 100
        if name is None:
            others += [float(used)] if known else []
        elif not known or not item.get("resets_at") or not item.get("measured_at"):
            return None
        else:
            main.append((name, float(used), item["resets_at"], item["measured_at"]))
    return tuple(BrokerQuotaWindow(name, max(used, *others) if name == "week" else used, resets, measured)
                 for name, used, resets, measured in main)


async def _spending(s: AsyncSession, key: tuple[str, str], first: CardKey, now: datetime, since: datetime) -> int:
    """Cards whose cost the measurement does not show yet: in hand, or finished after it.

    Whoever did not say whose subscription it is may be spending this one. So may a server executor of the
    same provider: the broker names its subscriptions by marks that cannot be compared with an address."""
    task, row = RoomTaskRow, OfficeExecutorRow
    found = await s.execute(select(task.room, task.task_id, row.runtime, row.account_provider, row.account_label).join(
        row, row.executor_id == task.holder_instance, isouter=True).where(or_(
            and_(task.lease_until > now, task.status.not_in(("done", "cancelled"))),
            and_(task.status == "done", task.lease_holder.is_not(None), task.updated_at > since))))
    return sum((room, task_id) != first and _may_share(key, runtime, provider, address)
               for room, task_id, runtime, provider, address in found)


def _may_share(key: tuple[str, str], runtime: str | None, provider: str | None, address: str | None) -> bool:
    if (runtime or "").startswith(RUNTIME):
        return (runtime or "").removeprefix(RUNTIME) == key[0]
    named = _PROVIDERS.get((provider or "").strip().casefold())
    return named in (None, key[0]) and _subscription(provider, address) in (None, key)
