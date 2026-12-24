"""How many cards the subscription of a session can still carry above its reserve (docs/office-batches.md).

Asked before a card is given or offered, under the lock of the broker admission and then the one of the file barrier
(`broker_reservations.take_turn`), so nobody counts the same room twice. The reckoning itself is `broker_quota`,
one for all. The address of a session is only its own word and cannot be compared with the marks of the broker."""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from math import isfinite
from typing import Any, Literal

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import pm_access
from vera_shared.office.batches import batch_mode
from vera_shared.office.executors.broker_account_store import StoredAccount, read_broker_accounts
from vera_shared.office.executors.broker_marks import open_mark
from vera_shared.office.executors.broker_port import BrokerAccount, BrokerQuotaWindow
from vera_shared.office.executors.broker_quota import (
    QUOTA_STALE,
    Login,
    QuotaView,
    quota_room,
    quota_view,
    shares_quota,
)
from vera_shared.office.executors.broker_reservations import NO_ROOM_LEFT, CardKey
from vera_shared.office.executors.broker_scale import RUN_QUOTA_ENV, parse_run_quota
from vera_shared.office.pm_presence import is_archived
from vera_shared.office.quota_spending import broker_runs, session_cards

log = logging.getLogger(__name__)
#: reserve: less than a tenth would be left. shared: it would be, if this is the subscription of the Broker (or of a
#: session, for the Broker). unknown: no reliable numbers, or cards in hand of which nobody knows the subscription
Why = Literal["reserve", "shared", "unknown"]
REASONS: dict[Why, str] = {
    "reserve": "reserve: после этой карточки останется меньше 10% лимита подписки",
    "shared": "shared: подписка может быть общей с Брокером, вместе останется меньше 10% лимита",
    "unknown": "unknown: остаток подписки неизвестен"}
#: The only place with this choice: cards for a session that asks by itself while its numbers do not allow any.
#: An offer never gets one
ON_REQUEST: dict[Why, int] = {"unknown": 1}
RUNTIME = "aibroker-"  # of a server executor, its provider follows
_PROVIDERS = {"anthropic": "claude", "claude": "claude", "openai": "codex", "chatgpt": "codex", "codex": "codex"}
_FIVE_HOURS = re.compile(r"5[\s-]?h(ours?)?( limit)?")
_WEEK = re.compile(r"(week(ly)?|7[\s-]?d(ays?)?)( limit)?( · all models)?")


@dataclass(frozen=True)
class Left:
    """why: what keeps the number low."""
    cards: int
    why: Why


UNKNOWN = Left(0, "unknown")


@dataclass(frozen=True)
class _Session:
    """A session by its own report, in the shape of `QuotaUser`."""
    login: Login
    last_account: BrokerAccount | None
    capacity_at: datetime


@dataclass(frozen=True)
class _Known:
    """same, shared, maybe: cards that surely, by provider, or possibly spend this subscription too.
    strict: the view as it is if the Broker has the same one, None if nobody can tell."""
    view: QuotaView
    strict: QuotaView | None
    same: int = 0
    shared: int = 0
    maybe: int = 0


class Gate:
    """May the queue give the next card to this instance. An own request, so `ON_REQUEST` applies."""

    def __init__(self, instance_id: str | None) -> None:
        self._me = instance_id
        self.left: Left | None = None

    @property
    def shut(self) -> Why | None:
        return self.left.why if self.left and not self.left.cards else None

    async def opens(self, s: AsyncSession, card: CardKey) -> bool:
        if batch_mode() != "on":
            return True
        if self.shut:  # nothing gets better during one request, but a run that already exists is finished
            return await _finishes_run(s, card)
        left = await cards_left(s, self._me, card) if self._me else UNKNOWN
        self.left = replace(left, cards=max(left.cards, ON_REQUEST.get(left.why, 0)))
        if self.shut:
            log.info("no card for %s: %s", self._me, self.shut)
        return not self.shut


async def first_with_quota(s: AsyncSession, card: CardKey, ranked: Iterable[str]) -> str | None:
    """Who gets the offer. Only a session with a known room, the card stays free for the others."""
    for ident in ranked:
        if batch_mode() != "on" or (left := await cards_left(s, ident, card)).cards:
            return ident
        log.info("no offer for %s: %s", ident, left.why)
    return None


async def cards_left(s: AsyncSession, instance_id: str, first: CardKey) -> Left:
    """first: the card that is asked about. A reservation it already has is not counted against it."""
    try:
        async with s.begin_nested():
            principal = await s.scalar(select(RoomLeaseInstanceRow.principal).where(
                RoomLeaseInstanceRow.instance_id == instance_id))
            server = bool(principal and pm_access.is_server(principal))
            if server and await _finishes_run(s, first):
                return Left(1, "reserve")
            known = await (_server if server else _own_report)(s, instance_id, first, datetime.now(UTC))
            return _judge(known) if known else UNKNOWN
    except Exception as exc:
        log.warning("card without its quota: %s", type(exc).__name__)
        return UNKNOWN


async def _finishes_run(s: AsyncSession, card: CardKey) -> bool:
    """The run of this card is already at the broker and costs nothing new."""
    return NO_ROOM_LEFT.admits(await open_mark(s, *card))


def _judge(known: _Known) -> Left:
    cost = parse_run_quota(os.environ.get(RUN_QUOTA_ENV))

    def room(view: QuotaView, held: int) -> int | None:
        return quota_room(view, held, cost)[0]

    if (alone := room(known.view, known.same)) is None:
        return UNKNOWN
    if alone < 1:
        return Left(0, "reserve")
    if not room(known.view, known.same + known.shared):
        return Left(0, "shared")
    cards = known.strict and room(known.strict, known.same + known.shared + known.maybe)
    return Left(cards, "reserve") if cards else UNKNOWN


async def _server(s: AsyncSession, instance_id: str, first: CardKey, now: datetime) -> _Known | None:
    """By the answers of the broker. Several names of one subscription share its windows and its runs."""
    accounts = await read_broker_accounts(s, now)
    me = next((one for one in accounts.values() if one.instance_id == instance_id), None)
    if me is None:
        return None
    view = quota_view(me, accounts.values(), now)
    if view.measured_at is None:
        return None
    runs, cards = await broker_runs(s, first, view.measured_at), await session_cards(s, view.measured_at)
    providers = [_provider(card.provider) for card in cards]
    return _Known(view, view, sum(shares_quota(me, accounts.get(run.principal, me), now) for run in runs),
                  providers.count(me.login[0]), providers.count(None))


async def _own_report(s: AsyncSession, instance_id: str, first: CardKey, now: datetime) -> _Known | None:
    """By the passports of the sessions themselves, of those that named the same provider and address."""
    row, inst = OfficeExecutorRow, RoomLeaseInstanceRow
    current = select(row).join(inst, and_(inst.instance_id == row.executor_id, inst.epoch == row.epoch))
    mine = await s.scalar(current.where(row.executor_id == instance_id))
    key = _subscription(mine.account_provider, mine.account_label) if mine else None
    if mine is None or key is None:
        return None
    same = [mine, *(one for one in await s.scalars(current.where(
        row.executor_id != instance_id, func.lower(func.trim(row.account_label)) == mine.account_label.strip().lower(),
        row.limits_measured_at >= now.replace(tzinfo=None) - QUOTA_STALE))  # an old passport may name an old plan
        if _subscription(one.account_provider, one.account_label) == key)]
    if len({one.plan.strip().casefold() for one in same if one.plan}) > 1:
        return None  # one address may have a personal and a team subscription
    sessions = [_session(one, key, now) for one in same]
    view = quota_view(sessions[0], sessions, now)
    if view.measured_at is None:
        return None
    accounts = await read_broker_accounts(s, now)
    runs, cards = await broker_runs(s, first, view.measured_at), await session_cards(s, view.measured_at)
    whose = [_subscription(card.provider, card.address) for card in cards]
    # another address of the same provider is no proof either: nobody has checked it
    others = [_provider(card.provider) in (None, key[0]) for card, sub in zip(cards, whose, strict=True) if sub != key]
    served = [accounts[run.principal].login[0] if run.principal in accounts else None for run in runs]
    return _Known(view, await _with_broker(s, view, key[0], accounts, now),
                  whose.count(key), served.count(key[0]), sum(others) + served.count(None))


async def _with_broker(s: AsyncSession, view: QuotaView, provider: str, accounts: dict[str, StoredAccount],
                       now: datetime) -> QuotaView | None:
    """The fullest of the windows here and at the Broker. None: it serves this provider, but its numbers are missing."""
    row, inst = OfficeExecutorRow, RoomLeaseInstanceRow
    names = {principal for principal, info, seen in await s.execute(
        select(inst.principal, inst.client_info, inst.last_seen_at).join(row, row.executor_id == inst.instance_id).where(
            row.runtime == RUNTIME + provider, inst.epoch == row.epoch)) if not is_archived(info, seen)}
    names |= {principal for principal, one in accounts.items() if one.login[0] == provider}
    if not names <= accounts.keys():
        return None
    views = [quota_view(accounts[name], accounts.values(), now) for name in names]
    if any(one.state != "ok" for one in views):
        return None
    return replace(view, used=_fullest([view.used, *(one.used for one in views)]))


def _fullest(windows: Collection[dict[str, float]]) -> dict[str, float]:
    return {name: max(used.get(name, 0.0) for used in windows) for name in {name for used in windows for name in used}}


def _provider(name: str | None) -> str | None:
    return _PROVIDERS.get((name or "").strip().casefold())


def _subscription(provider: str | None, address: str | None) -> tuple[str, str] | None:
    """The address stays inside as a digest: it is only compared."""
    name = _provider(provider)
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
