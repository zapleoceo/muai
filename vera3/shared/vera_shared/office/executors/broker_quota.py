"""Чья это подписка и сколько от неё осталось: для расчёта числа прогонов (broker_scale.py).

Имя учётки подписку не определяет: `owner` и `claude-2` бывают одной и той же. Подписка — это
провайдер и отпечаток из ответа брокера. Имена с одним отпечатком делят окна и резервы. Без
отпечатка или свежего ответа подписка не опознана: своих новых прогонов нет, а занятое таким
исполнителем держит место у всех имён этого провайдера."""
from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from vera_shared.office.executors.broker_port import BrokerAccount

#: окна лимита подписки, без любого из них лимит считается неизвестным
QUOTA_REQUIRED = ("5h", "week")
#: столько процентов окна остаётся после всех резервов и нового прогона
QUOTA_FLOOR = 5.0
#: брокер мерит окна раз в 10 минут; старше этого замер устарел
QUOTA_STALE = timedelta(minutes=30)
#: замер «из будущего» дальше этого — часы расходятся, сведения противоречивы
CLOCK_SKEW = timedelta(minutes=5)
#: ответ capacity старше этого — неизвестны и ёмкость брокера, и чья это сейчас подписка
CAPACITY_FRESH = timedelta(minutes=1)

#: провайдер и имя учётки из OFFICE_BROKER_EXECUTORS
Login = tuple[str, str]
#: провайдер и отпечаток подписки
QuotaKey = tuple[str, str]
QuotaState = Literal["ok", "unknown", "stale", "unmeasured", "conflict"]
#: почему брокер не назвал окон, хотя вход подтверждён (без входа причина другая, `login_unconfirmed`)
LOGIN_IN_ORDER = ("not_measured", "provider_no_data")


class QuotaUser(Protocol):
    @property
    def login(self) -> Login: ...

    @property
    def last_account(self) -> BrokerAccount | None: ...

    @property
    def capacity_at(self) -> datetime | None: ...


def _answered_key(who: QuotaUser) -> QuotaKey | None:
    """Подписка из последнего ответа брокера, сколько бы ему ни было."""
    (provider, name), account = who.login, who.last_account
    if account is None or account.account_id != name or account.fingerprint is None:
        return None
    return provider, account.fingerprint


def quota_key(who: QuotaUser, now: datetime) -> QuotaKey | None:
    """None — подписка не опознана: отпечатка нет, брокер ответил за другую учётку или ответ
    устарел, и вход с тех пор могли сменить."""
    return _answered_key(who) if _just_answered(who, now) else None


def shares_quota(one: QuotaUser, other: QuotaUser, now: datetime) -> bool:
    """Держит ли прогон одного долю другого. Неизвестность у одного провайдера считается общей."""
    if one.login[0] != other.login[0]:
        return False
    a, b = quota_key(one, now), quota_key(other, now)
    return a is None or b is None or a == b or one.login == other.login


@dataclass(frozen=True)
class QuotaView:
    state: QuotaState
    #: окно → использовано, процентов
    used: dict[str, float]
    reason: str
    #: самый старый из действующих замеров: прогоны, законченные позже, в нём не видны
    measured_at: datetime | None = None
    #: окна из used, чей замер устарел: резервы из них не вычитаются
    old: frozenset[str] = frozenset()

    @property
    def usable(self) -> bool:
        """Есть по чему решать: у «stale» без окон устарел сам ответ брокера."""
        return self.state in ("ok", "unmeasured") or self.state == "stale" and bool(self.used)


@dataclass(frozen=True)
class _Reading:
    at: datetime | None
    reset: datetime | None
    #: None — такого окна у подписки нет
    used: float | None

    def timed(self) -> bool:
        return self.at is not None and (self.used is None or self.reset is not None)

    def valid(self, now: datetime) -> bool:
        return (self.at is not None and now - self.at <= QUOTA_STALE
                and (self.reset is None or self.reset > now))

    def weight(self) -> tuple[bool, float, datetime | None]:
        """Больше израсходовано — строже; при равенстве верен поздний замер."""
        return self.used is not None, self.used or 0.0, self.at


def _time(raw: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _readings(account: BrokerAccount) -> list[tuple[str, _Reading]]:
    return [*((w.window, _Reading(_time(w.measured_at), _time(w.resets_at), w.percent_used))
              for w in account.quota_windows),
            *((a.window, _Reading(_time(a.measured_at), None, None))
              for a in account.absent_windows)]


def _contradict(a: _Reading, b: _Reading) -> bool:
    return a.at == b.at and ((a.used is None) != (b.used is None)
                             or abs((a.used or 0.0) - (b.used or 0.0)) > 1.0)


def _just_answered(who: QuotaUser, now: datetime) -> bool:
    return who.capacity_at is not None and now - who.capacity_at <= CAPACITY_FRESH


def _signed_in(account: BrokerAccount) -> bool:
    """Окна брокер называет только у подтверждённого входа."""
    return bool(account.quota_windows or account.absent_windows
                or account.quota_unknown in LOGIN_IN_ORDER)


def quota_view(me: QuotaUser, everyone: Iterable[QuotaUser], now: datetime) -> QuotaView:
    """Окна подписки по ответам capacity всех её имён: в каждом окне берётся самый строгий из
    действующих замеров. Окно, которого по ответу провайдера у подписки нет, не ограничивает.
    Действующего замера нет: state «stale», а в used последний известный остаток. Вход подтверждён, а
    окно брокер не назвал (сброшено или ещё не измерено): «unmeasured», в used остальные окна."""
    who, mine, key = f"учётка {'/'.join(me.login)}", me.last_account, quota_key(me, now)
    if mine is None:
        return QuotaView("unknown", {}, f"{who}: брокер не сообщил лимиты")
    if mine.account_id != me.login[1]:
        return QuotaView("conflict", {}, f"{who}: брокер ответил за {mine.account_id}")
    if key is None and _answered_key(me) is not None:
        return QuotaView("stale", {}, f"{who}: ответ брокера устарел")
    if key is None and _just_answered(me, now) and not mine.quota_windows and _signed_in(mine):
        return QuotaView("unmeasured", {}, f"{who}: вход есть, остаток ещё не измерен")
    if key is None:
        why = mine.quota_unknown or "брокер не дал отпечаток"
        return QuotaView("unknown", {}, f"{who}: подписка не опознана ({why})")
    accounts = {mine.account_id: [mine]}
    for other in everyone:
        # замер и отпечаток — из одного ответа, поэтому давний замер остаётся замером этой подписки
        if other is not me and _answered_key(other) == key and other.last_account is not None:
            accounts.setdefault(other.login[1], []).append(other.last_account)
    if len(accounts) > 1:
        who += f" (одна подписка: {', '.join(sorted(accounts))})"
    found: dict[str, list[_Reading]] = {name: [] for name in QUOTA_REQUIRED}
    for account in (a for same in accounts.values() for a in same):
        both = {w.window for w in account.quota_windows} & {
            a.window for a in account.absent_windows}
        if both:
            return QuotaView("conflict", {}, f"{who}: окно {', '.join(sorted(both))} и есть, и нет")
        for name, reading in _readings(account):
            if not reading.timed():
                return QuotaView("unknown", {}, f"{who}: окно {name} без времени")
            if reading.at is not None and reading.at > now + CLOCK_SKEW:
                return QuotaView("conflict", {}, f"{who}: замер {name} из будущего")
            if any(_contradict(reading, old) for old in found[name]):
                return QuotaView("conflict", {}, f"{who}: два разных замера {name} на "
                                                 f"{reading.at:%H:%M} UTC")
            found[name].append(reading)
    missing = [name for name in QUOTA_REQUIRED if not found[name]]
    if missing and not _signed_in(mine):
        why = mine.quota_unknown or "нет окна " + ", ".join(missing)
        return QuotaView("unknown", {}, f"{who}: лимиты неизвестны ({why})")
    used: dict[str, float] = {}
    counted: list[datetime] = []
    old: list[str] = []
    for name in (n for n in QUOTA_REQUIRED if found[n]):
        valid = [reading for reading in found[name] if reading.valid(now)]
        if not valid:
            old.append(name)
        strict = (max(valid, key=_Reading.weight) if valid
                  else max(found[name], key=lambda reading: reading.at or now))
        if strict.used is not None and strict.at is not None:
            renewed = strict.reset is not None and strict.reset <= now
            used[name] = 0.0 if renewed else strict.used
            if valid:
                counted.append(strict.at)
    if not used and not missing:
        return QuotaView("unknown", {}, f"{who}: ни одного действующего окна, остаток неизвестен")
    text = ", ".join(f"{n} осталось {max(0.0, 100 - used[n]):.0f}%" if n in used
                     else f"{n} ещё не измерено" if n in missing
                     else f"{n} у подписки нет" for n in QUOTA_REQUIRED)
    since = min(counted, default=None)
    if missing:
        return QuotaView("unmeasured", used, f"{who}: вход есть, {text}", since, frozenset(old))
    if old:
        return QuotaView("stale", used, f"{who}: замер {', '.join(old)} устарел, последний "
                                        f"известный: {text}", since, frozenset(old))
    return QuotaView("ok", used, f"{who}: {text}", since)


def quota_room(view: QuotaView, held: int, run_quota: dict[str, float]) -> tuple[int | None, str]:
    """Сколько новых прогонов подписки можно поставить при held резервах. None — лимиты неизвестны.

    После всех резервов и самого нового прогона в каждом окне остаётся не меньше QUOTA_FLOOR.
    Устаревшее или ещё не измеренное окно прогоны не останавливает: в устаревшем решает последний
    известный остаток без резервов, а исчерпание сообщает брокер (решение владельца 26.12)."""
    if not view.usable:
        return None, f"{view.reason} — новых прогонов нет"
    rooms: list[int] = []
    for name in view.used:
        cost = run_quota[name]
        kept = 0 if name in view.old else held
        left = 100.0 - view.used[name] - kept * cost
        room = math.floor((left - QUOTA_FLOOR) / cost + 1e-9)
        if room < 1:
            return 0, (f"{view.reason}; резервов {kept} по {cost:g}% → {name} свободно "
                       f"{max(0.0, left):g}%, нужно {QUOTA_FLOOR + cost:g}%, новых прогонов нет")
        rooms.append(room)
    if not rooms:
        return 1, f"{view.reason} → новых до 1"
    each = ", ".join(f"{n} {run_quota[n]:g}%" for n in view.used)
    return min(rooms), (f"{view.reason}; резервов {held}, "
                        f"оценка прогона {each} → новых до {min(rooms)}")
