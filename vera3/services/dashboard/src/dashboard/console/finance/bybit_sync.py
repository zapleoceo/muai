"""Bybit sync stores only owner-scoped review candidates, never postings."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

from fastapi import HTTPException
from vera_shared.finance import repo
from vera_shared.finance.recipient_name import identifies

from dashboard.console.finance import (
    balances,
    budget_agent,
    bybit,
    bybit_guard,
    bybit_pay,
    ledger,
    letter_decisions,
    letter_read,
)
from dashboard.console.studio_team import state as st

STORE = "finance_bybit"
CHANNEL = balances.BYBIT_CARD_CHANNEL
HASH = "bybit-card:"  # prefix of fin_transactions.external_hash for card operations
CARD_WAIT = 20  # seconds; longer than bybit_ledger.REQUEST_BUDGET, so the card gets the key before history goes on
UNREAD = {"purchases", "refunds", "authorizations", "partial"}  # with any of these errors the month is not read to its end
READ_LAG = timedelta(days=1)  # operations of the last day may still be on their way
RESUME = timedelta(hours=1)  # an older unfinished read starts again: statuses could have changed
CARD_BUDGET = 35  # seconds for the whole read; with the wait it stays under the 60 s limit of the proxy


async def status() -> dict:
    scope = bybit.account_scope()
    result = await st.find(STORE, scope) if scope else None
    if result:
        return {k: v for k, v in result.items() if k != "id"}
    return {"configured": bybit.configured(), "last_sync": None, "scope": None, "errors": [],
            "counts": {"received": 0, "added": 0, "hold": 0, "pending": 0, "declined": 0, "ignored": 0},
            "snapshot_saved": False}


def _candidate(tx: dict, moment: datetime) -> dict:
    kind = tx["kind"]
    key = f"bybit-{moment:%Y%m}" + tx["id"][:26]
    title = "Возврат по карте" if kind == "refund" else "Покупка по карте"
    name = tx.get("merchant", "")
    return {"id": key, "source": CHANNEL, "day": moment.date().isoformat(),
            "currency": tx["currency"], "amount": tx["amount"], "kind": kind,
            "title": f"{title} · {name or 'Bybit'}", "payer": "unknown", "account_owner": "unknown",
            "merchant": {"name": name, "category": "", "id": "", "scope": "", "mixed": False},
            "classification": "refund" if kind == "refund" else "receipt",
            "reason": "Сверьте сумму, плательщика и владельца счёта",
            "preview": moment.strftime("Bybit Card · %d.%m.%Y %H:%M"), "proof": tx["id"],
            "evidence": [key], "monthly_hint": False}


def _merchant(item: dict) -> str:
    return (item.get("merchant") or {}).get("name", "")


def _named(old: dict, new: dict) -> dict:
    """A stored operation only gains the shop name it lacked; everything else stays as first read."""
    return old if _merchant(old) or not _merchant(new) else {**old, "title": new["title"], "merchant": new["merchant"]}


async def _name_rows(items: dict, answered: set[str]) -> None:
    """The mirror has no recipient for card rows, so the name goes to them here, in the same transaction."""
    async with st._use() as s:
        await repo.fill_counterparty(s, {
            HASH + item["proof"]: name for item in items.values()
            if item["proof"] not in answered and identifies(name := _merchant(item))})


async def _snapshot(total: str, errors: list) -> bool:
    state = await st.find(balances.STORE, "USD") or {}
    day = ledger.today().isoformat()
    points = state.get("snapshots", [])
    for point in points:
        if point["account"].casefold() == "bybit" and point["day"] == day:
            if point.get("provider") != "bybit":
                errors.append("manual_snapshot")
                return False
            if Decimal(point["balance"]) == Decimal(total):
                return True
            point["balance"] = total
            break
    else:
        points.append({"account": "Bybit", "day": day, "balance": total, "provider": "bybit"})
    await st.edit(balances.STORE, "USD", state.get("rev", 0), {**state, "snapshots": points})
    return True


def covers(doc: dict | None, through: datetime) -> bool:
    """Was the month read to its end after `through`? A later refused read does not undo it."""
    return bool(doc and doc["at"]) and datetime.fromisoformat(doc["at"]) >= through


def _progress(cache: dict | None, end: int) -> dict:
    """The unfinished read of the month to go on with, or a new one. `end` stays the same for all its pages."""
    old = (cache or {}).get("progress")
    if old and datetime.fromisoformat(old["at"]) > datetime.now(UTC) - RESUME:
        return old
    return {"at": st.clock(), "end": end, "lists": {}}


async def sync(month: str, *, rollover: bool = False) -> dict:
    start, end = ledger.period(month)
    if start > ledger.today():
        raise HTTPException(422, "Выберите текущий или прошедший месяц")
    scope = bybit.account_scope()
    if not scope:
        return {**await status(), "errors": ["config"]}
    left, right = (int(datetime.combine(d, time(), st.TZ).timestamp()*1000) for d in (start, end))
    right = min(right, int(datetime.now(UTC).timestamp()*1000))
    month_key = f"{scope}/{start:%Y-%m}"
    try:
        async with bybit_guard.hold(scope, wait_s=CARD_WAIT):
            return await _read_and_save(scope, month_key, left, right, rollover)
    except bybit_guard.Busy:
        raise HTTPException(409, "Bybit уже читается. Повторите через минуту") from None
    except TimeoutError:
        raise HTTPException(504, "Bybit отвечает слишком долго. Повторите через несколько минут") from None


async def _read_and_save(scope: str, month_key: str, left: int, right: int, rollover: bool) -> dict:
    """The caller holds the key until the month is committed, so the next read goes on from these pages.

    Order of locks: the key, then the Studio lock. Never take the key inside `st.atomic`.
    """
    async with asyncio.timeout(CARD_BUDGET) as limit:
        progress = _progress(await st.find(STORE, month_key), right)
        right = progress["end"]
        result = await bybit.snapshot(left, right, progress["lists"], limit.when() - 1)
    errors = list(result["errors"])
    counts = {k: result.get(k, 0) for k in ("hold", "pending", "declined", "ignored")}
    counts.update(received=len(result["transactions"]), added=0)
    async with st.atomic():
        if bybit.account_scope() != scope:
            raise HTTPException(409, "Подключение изменилось. Повторите сверку")
        cache = await st.find(STORE, month_key) or {"items": {}}
        items = cache["items"]
        async with st._use() as s:
            answered = {key.removeprefix(HASH) for key in await repo.owner_answered(
                s, [HASH + item["proof"] for item in items.values()])}
        for tx in result["transactions"]:
            if (tx["kind"] not in ("expense", "refund") or not left <= tx["at"] < right
                    or not re.fullmatch("[0-9a-f]{64}", tx["id"])):
                counts["ignored"] += 1
                continue
            moment = datetime.fromtimestamp(tx["at"]/1000, st.TZ)
            record = _candidate(tx, moment)
            if old := items.get(record["id"]):
                if old["proof"] not in answered:
                    items[record["id"]] = _named(old, record)
                continue
            items[record["id"]] = record
            counts["added"] += 1
        # `at` is the last time the month was read to its end. An unfinished read keeps the old one and its pages.
        if result["configured"] and not UNREAD.intersection(errors):
            await st.put(STORE, month_key, {"items": items, "at": progress["at"]})
            await _name_rows(items, answered)
        elif items or progress["lists"]:
            await st.put(STORE, month_key, {"items": items, "at": cache.get("at"), "progress": progress})
            await _name_rows(items, answered)
        saved = False
        if not rollover and result["scope"] == "all" and result.get("total_usd") is not None:
            saved = await _snapshot(result["total_usd"], errors)
        report = {"configured": result["configured"], "last_sync": st.clock(), "scope": result["scope"],
                  "counts": counts, "errors": errors, "snapshot_saved": saved,
                  "refusals": result.get("refusals", {})}
        if not rollover:
            await st.put(STORE, scope, report)
        return report


async def proposal(key: str) -> dict | None:
    if key.startswith("evt-"):
        return await letter_read.proposal(key)
    if key.startswith(bybit_pay.KEY):
        return await bybit_pay.proposal(key)
    scope = bybit.account_scope()
    if not scope or not key.startswith("bybit-"):
        return None
    doc = await st.find(STORE, scope + "/" + key[6:10] + "-" + key[10:12])
    if not doc or key not in doc["items"]:
        return None
    item = doc["items"][key]
    return {**item, "excerpt": item["title"] + " · " + item["amount"] + " " + item["currency"]}


async def confirmed(items: Iterable[dict]) -> dict[str, dict]:
    """Card operations the owner has already explained in the feed: proposal id -> marks for the screens.

    The link is the operation number of the exchange and the account of the active key, never a name or an amount.
    """
    hashes = {HASH + item["proof"]: item["id"] for item in items}
    ref = "bybit:" + bybit.account_scope()
    said = await repo.owner_explanations({ref}, list(hashes))
    repeats = await repo.card_repeats(ref, [key for key in hashes if key not in said])
    marks = {hashes[key]: {"confirmed": True, "explanation": words, "needs_review": False} for key, words in said.items()}
    for key, words in repeats.items():
        marks[hashes[key]] = {"explained_by": "owner_rule", "explanation": words, "needs_review": False}
    return marks


async def review(month: str, size: int | None = budget_agent.PAGE) -> dict:
    """Письма месяца и операции карты Bybit. Журнал читается один раз."""
    rows = await st.rows(ledger.STORE)
    return await append_review(await budget_agent.BudgetAgent.review(month, size=size, rows=rows), month, rows)


async def append_review(page: dict, month: str, rows: list[dict]) -> dict:
    scope = bybit.account_scope()
    if not scope:
        return page
    first, last = ledger.period(month)
    cache = await st.find(STORE, f"{scope}/{first:%Y-%m}")
    if not cache:
        return await bybit_pay.append_review(page, month, rows, scope)
    through = min(datetime.combine(last, time(), st.TZ), datetime.now(UTC) - READ_LAG)
    answered = await confirmed(cache["items"].values())
    known = letter_decisions.known_signatures(rows) | {letter_decisions.signature(r) for r in page["items"]}
    existing = {r["id"]: r for r in rows}
    for key, item in cache["items"].items():
        old = existing.get(key)
        if old and not old.get("reopened"):
            continue
        signature = letter_decisions.signature(item)
        page["items"].append({**item, **answered.get(key, {}), "possible_duplicate": signature in known,
                              "rev": old["rev"] if old else 0})
        known.add(signature)
    page["items"].sort(key=lambda item: item["day"], reverse=True)
    page["channels"].append(CHANNEL)
    page["coverage"].append({"source": CHANNEL, "latest": cache["at"], "partial": not covers(cache, through),
                             "gaps": 0, "missing_amount": 0, "unfinished": 0})
    return await bybit_pay.append_review(page, month, rows, scope)
