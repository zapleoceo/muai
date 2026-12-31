"""Очередь «На разбор»: одна сборка строк и для списка на экране, и для числа в меню."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time as clock
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from functools import partial
from weakref import WeakKeyDictionary

from vera_shared.finance import deposit_repo, feed
from vera_shared.inbox import event_repo as repo

from dashboard.console.finance import (
    bybit,
    bybit_sync,
    ledger,
    letter_query,
    mono_sync,
    overview,
    poster,
    poster_names,
    poster_review,
    receipt,
    review_queue_repo,
    same_purchase,
    scope,
)
from dashboard.console.financier import owner_queue, pair_agent, pair_review
from dashboard.console.studio_team import state as st
from dashboard.shared_read import SharedRead

log = logging.getLogger(__name__)
KINDS = (ledger.STORE, "finance_review", bybit_sync.STORE, mono_sync.CACHE, poster_review.STORE, same_purchase.STORE)
# Mono отмечает в подключении каждое чтение банка. На строки очереди эти часы не влияют.
CLOCKS = {"last", "due", "retry", "next_profile", "profile", "recent", "cursor"}
# Письмо той же переписки за другой месяц отпечаток не видит, поэтому сборка живёт недолго.
MAX_AGE_S = 600
KEEP_MONTHS = 3


def settled(row: dict) -> bool:
    """Отказ или предложение: денег не двигали, решения не требуют."""
    return (row["origin"] == "candidate" and row.get("needs_review", True) is False
            and not row.get("confirmed") and row.get("explained_by") != "owner_rule")


def waiting(row: dict) -> bool:
    """Строка ждёт владельца: предложение, операция кафе на проверке, вопрос о счёте или о паре похожих строк (`asks`).

    Подтверждённое владельцем не спрашивают второй раз, даже если у записи нет счёта.
    """
    if row.get("asks"):
        return True
    if row["origin"] == "candidate" and row.get("needs_review", True) is False:
        return False
    if row.get("confirmed") or row.get("classification") == "offer":
        return False
    return row["origin"] == "candidate" or row.get("review") == "pending"


async def _collect(month: str) -> list[dict]:
    page, book = await asyncio.gather(bybit_sync.review(month, size=None), overview.read(limit=None, review_only=True))
    found = {r["id"]: r for r in page["items"]}
    attached = page.get("attached", {})
    rows = {}
    confirmed_refs = set(page.get("merchant_evidence_refs", ()))
    for row in book["items"]:  # новые сверху: у ежемесячной записи остаётся последний срок
        if confirmed_refs and row.get("twins"):
            matches = [twin for twin in row["twins"] if twin["ref"] not in confirmed_refs]
            row = {**row, "twins": [] if ledger.ref(row) in confirmed_refs else matches}
            if row.get("asks") == "pair" and not row["twins"]:
                row.pop("asks")
        rows.setdefault(row["id"], {**found.get(row["id"], {}), **row, **attached.get(row["id"], {})})
    for key, row in found.items():
        rows.setdefault(key, {**row, "origin": "candidate", "movement_day": row["day"]})
    kept = []
    for row in rows.values():
        # An unanswered explanation needs attention but never changes the calendar's posting state.
        pending = waiting(row) or any(tx["status"] in ("unknown", "needs_owner") for tx in row.get("txs", ()))
        if pending or settled(row):
            kept.append({**row, "open": pending})
    assessments = pair_review.assess(list(rows.values()))
    for item in kept:
        if item.get("asks") == "pair" and (assessment := assessments.get(ledger.ref(item))):
            if pair_agent.eligible(item) and assessment["decision"] == "owner":
                state = await st.find(pair_agent.STATE, pair_agent.state_key(item["id"]))
                if state and state.get("group") == pair_agent.group_mark(item):
                    assessment = {**assessment, "decision": state["decision"], "basis": state["reason"]}
                else:
                    assessment = {**assessment, "decision": "agent_pending", "basis": "Финансист проверит первоисточники."}
            item["pair_review"] = assessment
    return sorted(kept, key=lambda r: r["movement_day"], reverse=True)


def _still(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if k not in CLOCKS}


async def _connections() -> list[dict]:
    """Подключения Mono без времени чтения банка."""
    return [{**_still(doc), "accounts": {key: _still(account) for key, account in sorted(doc.get("accounts", {}).items())}}
            for doc in await st.rows(mono_sync.STORE)]


async def _letters(start: date, end: date) -> list:
    if not letter_query.enabled():
        return []
    left, right = (datetime.combine(d, time(), st.TZ).astimezone(UTC).replace(tzinfo=None) for d in (start, end))
    return [await review_queue_repo.letters_mark(left - receipt.EARLY, right + receipt.LATE), sorted(await repo.work_chats())]


async def _answers() -> list:
    """Ответ в ленте лежит вне документов Финансов."""
    if not (scope := bybit.account_scope()):
        return []
    cards = [item for doc in await st.rows(bybit_sync.STORE) if doc["id"].startswith(scope + "/") for item in doc["items"].values()]
    return sorted((key, said["explanation"]) for key, said in (await bybit_sync.confirmed(cards)).items())


async def _cafe() -> list:
    return await deposit_repo.entries(poster_names.SOURCE + ":" + poster.account_scope()) if poster.configured() else []


async def _mark(month: str) -> str:
    """Дешёвый отпечаток всего, от чего зависят строки. Не изменился — очередь не пересобирается."""
    start, end = ledger.period(month)
    parts = await asyncio.gather(review_queue_repo.documents_mark(KINDS), _connections(), _letters(start, end), _answers(), _cafe())
    if feed.shown():
        refs = await scope.confirmed_refs()
        parts.extend([sorted(refs), await feed.review_mark(refs)])
    return hashlib.sha256(repr([str(start), str(ledger.today()), bybit.account_scope(), *parts]).encode()).hexdigest()


@dataclass
class _Shelf:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    marking: SharedRead[str] = field(default_factory=SharedRead)
    building: SharedRead[dict] = field(default_factory=SharedRead)
    months: dict[str, tuple[float, dict]] = field(default_factory=dict)
    scopes: dict[str, tuple[str, str]] = field(default_factory=dict)
    refresh: asyncio.Task | None = None


_shelves: WeakKeyDictionary[asyncio.AbstractEventLoop, _Shelf] = WeakKeyDictionary()


def _scopes() -> tuple[str, str]:
    return bybit.account_scope(), poster.account_scope()


async def _build(shelf: _Shelf, month: str, mark: str) -> dict:
    items = await _collect(month)
    built = {"month": month, "cursor": mark, "count": sum(r["open"] for r in items), "items": items}
    shelf.months.pop(month, None)
    shelf.months[month] = (clock.monotonic(), built)
    shelf.scopes[month] = _scopes()
    while len(shelf.months) > KEEP_MONTHS:
        del shelf.months[next(iter(shelf.months))]
    return built


async def _locked_mark(shelf: _Shelf, month: str) -> str:
    async with shelf.lock:
        return await _mark(month)


async def read(month: str = "") -> dict:
    """Строки очереди и `count` ждущих. Одновременные запросы по тем же данным ждут одну сборку.

    Не дождался счётчик меню или закрылась вкладка — сборка доходит до конца и достаётся следующему."""
    month = f"{ledger.period(month)[0]:%Y-%m}"
    shelf = _shelves.setdefault(asyncio.get_running_loop(), _Shelf())
    key = (month, *_scopes())
    mark = await shelf.marking.get(key, partial(_locked_mark, shelf, month))
    at, known = shelf.months.get(month, (0.0, {}))
    if known.get("cursor") == mark and clock.monotonic() - at < MAX_AGE_S:
        return known
    return await shelf.building.get((month, mark), partial(_build, shelf, month, mark))


async def latest() -> dict:
    """Последняя собранная очередь сразу, а сверка и пересборка идут следом. Ждёт только первый читатель.

    Для чисел на столе: экран открывается чаще, чем меняется очередь. Списку операций нужен `read`."""
    month = f"{ledger.period('')[0]:%Y-%m}"
    shelf = _shelves.setdefault(asyncio.get_running_loop(), _Shelf())
    if month not in shelf.months or shelf.scopes.get(month) != _scopes():
        return await read(month)
    if shelf.refresh is None or shelf.refresh.done():
        shelf.refresh = asyncio.create_task(_refresh(month))
    return shelf.months[month][1]


async def _refresh(month: str) -> None:
    try:
        await read(month)
    except Exception:  # noqa: BLE001 — записан в журнал; на столе остаётся прежнее число
        log.exception("очередь «На разбор» не пересобрана")


async def counts(month: str = "", *, ready: bool = False) -> dict:
    """Числа для меню. `None` — неизвестно, это не ноль. `ready` — по последней собранной очереди (`latest`)."""
    queue = await (latest() if ready else read(month))
    numbers = {"month": queue["month"], "cursor": queue["cursor"], "review": queue["count"]}
    if not feed.shown():
        return {**numbers, "questions": 0}
    asked = await owner_queue.current()
    return {**numbers, "questions": asked["left"] + bool(asked["question"]) if asked["available"] else None}
