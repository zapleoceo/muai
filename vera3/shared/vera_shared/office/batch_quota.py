"""How many cards the subscription of a session can still carry above its reserve (docs/office-batches.md).

Asked before a card is given or offered, under the lock of the broker admission and then the one of the file barrier
(`broker_reservations.take_turn`), so nobody counts the same room twice. The reckoning itself is `broker_quota`,
one for all. The address of a session is only its own word and cannot be compared with the marks of the broker."""
from __future__ import annotations

import logging
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from operator import itemgetter
from typing import Any, Literal

from sqlalchemy import and_, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorReportRow, OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import pm_access
from vera_shared.office.batches import batch_mode
from vera_shared.office.executors.broker_account_store import StoredAccount, read_broker_accounts
from vera_shared.office.executors.broker_marks import open_mark, submitter_of
from vera_shared.office.executors.broker_quota import (
    QUOTA_STALE,
    QuotaView,
    quota_room,
    quota_view,
    shares_quota,
)
from vera_shared.office.executors.broker_reservations import NO_ROOM_LEFT, CardKey, one_at_a_time
from vera_shared.office.executors.broker_scale_settings import RUN_QUOTA_ENV, parse_run_quota
from vera_shared.office.quota_spending import STARTS, broker_runs, session_cards
from vera_shared.office.session_quota import (
    first_received,
    not_after,
    provider_of,
    quota_user,
    subscription_of,
)
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
#: reserve: less than a twentieth would be left. shared: it would be, if this is the subscription of the Broker (or of a
#: session, for the Broker). unknown: no reliable numbers, or cards in hand of which nobody knows the subscription
Why = Literal["reserve", "shared", "unknown"]
REASONS: dict[Why, str] = {
    "reserve": "reserve: после этой карточки останется меньше 5% лимита подписки",
    "shared": "shared: подписка может быть общей с Брокером, вместе останется меньше 5% лимита",
    "unknown": ("unknown: остаток подписки не подтверждён. Передайте паспорт со свежими лимитами из get_usage "
                "(room_executor_report) и запросите работу снова")}
RUNTIME = "aibroker-"  # of a server executor, its provider follows


@dataclass(frozen=True)
class Left:
    """why: what keeps the number low."""
    cards: int
    why: Why


UNKNOWN = Left(0, "unknown")


@dataclass(frozen=True)
class _Known:
    """same, shared, maybe: cards that surely, by provider, or possibly spend this subscription too.
    strict: the view as it is if the Broker has the same one, None if nobody can tell."""
    view: QuotaView
    strict: QuotaView | None
    same: int = 0
    shared: int = 0
    maybe: int = 0


async def stops(s: AsyncSession, instance_id: str | None) -> bool:
    """Is a low or unknown rest a refusal for this instance. Only for a server executor: the subscription of a
    session is limited by its provider, here the number is only told (decision of the owner)."""
    principal = await _principal(s, instance_id)
    return bool(principal and pm_access.is_server(principal))


class Gate:
    """May the queue give the next card to this instance. A server executor needs a proof of what is left."""

    def __init__(self, instance_id: str | None) -> None:
        self._me = instance_id
        self._stops = False
        self.left: Left | None = None

    @property
    def shut(self) -> Why | None:
        return self.left.why if self._stops and self.left and not self.left.cards else None

    async def opens(self, s: AsyncSession, card: CardKey) -> bool:
        if batch_mode() != "on":
            return True
        if self.shut:  # nothing gets better during one request, but a run that already exists is finished
            return await _finishes_run(s, await _principal(s, self._me), card)
        self.left = await cards_left(s, self._me, card) if self._me else UNKNOWN
        self._stops = not self.left.cards and await stops(s, self._me)
        if self.shut:
            log.info("no card for %s: %s", self._me, self.shut)
        return not self.shut


async def first_with_quota(s: AsyncSession, card: CardKey, ranked: Iterable[str]) -> str | None:
    """Who gets the offer. A server executor only with a known room, the card stays free for the others."""
    for ident in ranked:
        if batch_mode() != "on" or not await stops(s, ident) or (left := await cards_left(s, ident, card)).cards:
            return ident
        log.info("no offer for %s: %s", ident, left.why)
    return None


async def nobody_has_room(s: AsyncSession, card: CardKey) -> bool:
    """Only server executors are here, and the subscription of none of them allows a card. For the one who tells the owner."""
    if batch_mode() != "on":
        return False
    row, inst, since = OfficeExecutorRow, RoomLeaseInstanceRow, utc_naive_now() - QUOTA_STALE
    here = list(await s.scalars(select(inst.instance_id).join(row, and_(
        row.executor_id == inst.instance_id, row.epoch == inst.epoch)).where(
        inst.last_seen_at >= since).order_by(inst.instance_id)))
    for ident in here:
        if not await stops(s, ident) or (await cards_left(s, ident, card)).cards:
            return False
    return bool(here)


async def room_for_new_run(instance_id: str, card: CardKey) -> bool:
    """The card may have been given only to finish its run (`_finishes_run`). That run is over without a result,
    so the next one needs the proof of any other card."""
    if batch_mode() != "on":
        return True
    async with one_at_a_time(), get_session() as s:
        return bool((await cards_left(s, instance_id, card, new_run=True)).cards)


async def cards_left(s: AsyncSession, instance_id: str, first: CardKey, *, new_run: bool = False) -> Left:
    """first: the card that is asked about. A reservation it already has is not counted against it.
    new_run: a run that the card already has is no reason to give it."""
    try:
        async with s.begin_nested():
            principal = await _principal(s, instance_id)
            if not new_run and await _finishes_run(s, principal, first):
                return Left(1, "reserve")
            known = await (_server if principal and pm_access.is_server(principal) else _own_report)(s, instance_id, first, datetime.now(UTC))
            return _judge(known) if known else UNKNOWN
    except Exception as exc:
        log.warning("card without its quota: %s", type(exc).__name__)
        return UNKNOWN


async def share_left(s: AsyncSession, instance_id: str, card: CardKey) -> float | None:
    """The share of the subscription, in percent, that stays after this card: the smallest window.

    The same reckoning as `cards_left`, for the PM brief: a server executor by the answers of the
    Broker, a session by the passports of every session of its account, the cards they already hold
    counted against it. A measurement older than QUOTA_STALE is none. None: nothing reliable is
    known."""
    row = OfficeExecutorRow
    try:
        async with s.begin_nested():
            principal = await _principal(s, instance_id)
            server = bool(principal and pm_access.is_server(principal))
            passport = await s.scalar(select(row.principal).where(row.executor_id == instance_id))
            if not server and principal != passport:
                return None  # the passport of another account says nothing about this session
            reckon = _server if server else _own_report
            known = await reckon(s, instance_id, card, datetime.now(UTC))
            this = 0 if await _finishes_run(s, principal, card) else 1
    except Exception as exc:
        log.warning("share of the quota unknown: %s", type(exc).__name__)
        return None
    if known is None or known.strict is None:
        return None
    cost = parse_run_quota(flags.text(RUN_QUOTA_ENV))
    held = known.same + known.shared
    left: list[float] = []
    for view, cards in ((known.view, held), (known.strict, held + known.maybe)):
        if view.state != "ok" or not view.used:
            return None
        left += [100.0 - used - (cards + this) * cost[name] for name, used in view.used.items()]
    return max(0.0, min(left))


async def _principal(s: AsyncSession, instance_id: str | None) -> str | None:
    return await s.scalar(select(RoomLeaseInstanceRow.principal).where(
        RoomLeaseInstanceRow.instance_id == instance_id)) if instance_id else None


async def _finishes_run(s: AsyncSession, principal: str | None, card: CardKey) -> bool:
    """The run of this card is already at the broker and costs nothing new. Only for the executor that started it,
    and only while nobody else has held the card since: then its fence still leads to this run."""
    if not principal or not pm_access.is_server(principal):
        return False
    mark, later = await open_mark(s, *card), RoomTaskEventRow
    if mark is None or submitter_of(mark) != principal or not NO_ROOM_LEFT.admits(mark):
        return False
    return not await s.scalar(select(exists().where(
        later.room == mark.room, later.task_id == mark.task_id, later.kind.in_(STARTS),
        later.fencing_token > mark.fencing_token, later.agent != principal)))


def _judge(known: _Known) -> Left:
    cost = parse_run_quota(flags.text(RUN_QUOTA_ENV))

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


async def _broker_accounts(s: AsyncSession, now: datetime) -> dict[str, StoredAccount]:
    return {name: replace(one, last_account=not_after(
                one.last_account, min(one.capacity_at or now, now), one.received))
            for name, one in (await read_broker_accounts(s, now)).items()}


async def _server(s: AsyncSession, instance_id: str, first: CardKey, now: datetime) -> _Known | None:
    """By the answers of the broker. Several names of one subscription share its windows and its runs."""
    accounts = await _broker_accounts(s, now)
    me = next((one for one in accounts.values() if one.instance_id == instance_id), None)
    if me is None:
        return None
    view = quota_view(me, accounts.values(), now)
    if view.measured_at is None:
        return None
    runs, cards = await broker_runs(s, first, view.measured_at), await session_cards(s, view.measured_at)
    providers = [provider_of(card.provider) for card in cards]
    return _Known(view, view, sum(shares_quota(me, accounts.get(run.principal, me), now) for run in runs),
                  providers.count(me.login[0]), providers.count(None))


async def _own_report(s: AsyncSession, instance_id: str, first: CardKey, now: datetime) -> _Known | None:
    """By the passports of the sessions themselves, of those that named the same provider and address."""
    row, inst, report = OfficeExecutorRow, RoomLeaseInstanceRow, OfficeExecutorReportRow
    # each passport with its reports: no 5-hour window of a day ago still holds, so older ones are not needed
    current = select(row, report.at, report.body).join(
        inst, and_(inst.instance_id == row.executor_id, inst.epoch == row.epoch)).outerjoin(
        report, and_(report.executor_id == row.executor_id,
                     report.at >= now.replace(tzinfo=None) - timedelta(days=1))).order_by(report.at, report.id)
    own = (await s.execute(current.where(row.executor_id == instance_id))).all()
    mine = own[0][0] if own else None
    key = subscription_of(mine.account_provider, mine.account_label) if mine else None
    if mine is None or key is None:
        return None
    rows = [*own, *(await s.execute(current.where(
        row.executor_id != instance_id, func.lower(func.trim(row.account_label)) == mine.account_label.strip().lower(),
        row.limits_measured_at >= now.replace(tzinfo=None) - QUOTA_STALE))).all()]  # an old passport may name an old plan
    reports: dict[OfficeExecutorRow, list[tuple[datetime | None, Any]]] = {}
    measured: dict[OfficeExecutorRow, list[Any]] = {}
    for one, at, body in rows:
        if subscription_of(one.account_provider, one.account_label) == key:
            limits = body.get("limits") if isinstance(body, dict) else None
            reports.setdefault(one, []).append((at, limits))
            if _same_account(one, body) and isinstance(limits, list) and limits:
                measured[one] = limits  # the reports go by time, so the last one stays
    if len({one.plan.strip().casefold() for one in reports if one.plan}) > 1:
        return None  # one address may have a personal and a team subscription
    # one subscription: a session that registered again repeats a measurement the server already has
    first_at = first_received(sorted((pair for seen in reports.values() for pair in seen if pair[0]), key=itemgetter(0)))
    sessions = [quota_user(one, key, now, first_at, measured.get(one)) for one in reports]
    view = quota_view(sessions[0], sessions, now)
    if view.measured_at is None:
        return None
    accounts = await _broker_accounts(s, now)
    runs, cards = await broker_runs(s, first, view.measured_at), await session_cards(s, view.measured_at)
    whose = [subscription_of(card.provider, card.address) for card in cards]
    # another address of the same provider is no proof either: nobody has checked it
    others = [provider_of(card.provider) in (None, key[0]) for card, sub in zip(cards, whose, strict=True) if sub != key]
    served = [accounts[run.principal].login[0] if run.principal in accounts else None for run in runs]
    return _Known(view, await _with_broker(s, view, key[0], accounts, now),
                  whose.count(key), served.count(key[0]), sum(others) + served.count(None))


def _same_account(row: OfficeExecutorRow, body: Any) -> bool:
    """A report of get_usage made for the account the passport names now. Limits of an earlier
    account, which `apply_profile` has dropped, are never taken back from the journal."""
    if not isinstance(body, dict) or body.get("limits_source") != "get_usage":
        return False
    account = body.get("account") if isinstance(body.get("account"), dict) else {}
    named = (account.get("provider"), account.get("label"))
    return (named == (row.account_provider, row.account_label)
            and body.get("broker_account") == row.broker_account)


async def _with_broker(s: AsyncSession, view: QuotaView, provider: str, accounts: dict[str, StoredAccount],
                       now: datetime) -> QuotaView | None:
    """The fullest of the windows here and at the Broker. None: it serves this provider, but its numbers are missing."""
    row, inst = OfficeExecutorRow, RoomLeaseInstanceRow
    names = set(await s.scalars(select(inst.principal).join(row, row.executor_id == inst.instance_id).where(
        row.runtime == RUNTIME + provider, inst.epoch == row.epoch)))
    names |= {principal for principal, one in accounts.items() if one.login[0] == provider}
    if not names <= accounts.keys():
        return None
    views = [quota_view(accounts[name], accounts.values(), now) for name in names]
    if any(one.state != "ok" for one in views):
        return None
    return replace(view, used=_fullest([view.used, *(one.used for one in views)]))


def _fullest(windows: Collection[dict[str, float]]) -> dict[str, float]:
    return {name: max(used.get(name, 0.0) for used in windows) for name in {name for used in windows for name in used}}
