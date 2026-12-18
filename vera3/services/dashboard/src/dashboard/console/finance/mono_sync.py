"""One short transaction per reservation and per result. I/O outside transactions."""
from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import suppress
from datetime import date, datetime
from decimal import Decimal

from fastapi import HTTPException
from vera_shared import crypto

from dashboard.console.finance import balances, enrichment, mono
from dashboard.console.studio_team import state as st

STORE = "finance_mono"
CACHE = "finance_mono_month"
INTERVAL = 65


def _vault(doc: dict) -> dict:
    if not doc["encrypted"].startswith(crypto.ENCRYPTED_PREFIX):
        raise ValueError
    return json.loads(crypto.decrypt(doc["encrypted"]))


def _seal(token: str, accounts: list) -> str:
    value = crypto.encrypt(json.dumps({"token": token, "refs": {a["key"]: a["ref"] for a in accounts}}))
    if not value.startswith(crypto.ENCRYPTED_PREFIX):
        raise ValueError
    return value


def _day(ts: int) -> date:
    return datetime.fromtimestamp(ts, st.TZ).date()


def _start(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=st.TZ).timestamp())


async def _points(a: dict, values: dict) -> None:
    doc = await st.find(balances.STORE, a["currency"]) or {}
    points = {(p["account"].casefold(), p["day"]): p for p in doc.get("snapshots", [])}
    changed = False
    for day, (ts, amount, estimated) in values.items():
        index = a["account"].casefold(), day
        old = points.get(index)
        if old and (old.get("mono") != a["key"] or old["ts"] > ts):
            continue
        if old and old["ts"] == ts and old.get("profile") and estimated:
            continue
        points[index] = {"estimated": estimated, "profile": a.get("profile", False), "account": a["account"], "day": day, "balance": amount, "mono": a["key"],
                         "ts": ts, "observed_at": datetime.fromtimestamp(ts, st.TZ).isoformat()}
        changed = True
    if changed:
        await st.edit(balances.STORE, a["currency"], doc.get("rev", 0),
                      {**doc, "snapshots": list(points.values())})


async def _save_profile(owner: str, token: str, person: str, rows: list, now: int, since: int) -> None:
    async with st.atomic():
        for other in mono.OWNERS:
            state = await st.find(STORE, other) or {}
            if other != owner and state.get("person") == person:
                raise HTTPException(409, "Этот профиль уже подключён в другой группе.")
        doc = await st.find(STORE, owner) or {}
        if doc.get("person", person) != person:
            raise HTTPException(409, "Этот раздел уже привязан к другому владельцу.")
        accounts = doc.get("accounts", {})
        for a in accounts.values():
            a["active"] = False
        for row in rows:
            key = row["key"]
            a = accounts.setdefault(key, {"cursor": now, "recent": 0, "account": row["account"]})
            a.update(currency=row["currency"], active=True, credit=row["credit"], net=row["net"])
            day = _day(now).isoformat()
            a.setdefault("limits", {})[day] = row["credit"]
            await _points({**a, "key": key, "profile": True}, {day: (now, row["net"], False)})
        await st.put(STORE, owner, {**doc, "person": person, "accounts": accounts, "profile": now,
                                    "since": min(doc.get("since", since), since), "retry": False,
                                    "encrypted": _seal(token, rows)})


async def connect(owner: str, token: str, since: date) -> None:
    if not crypto.token_secret():
        raise HTTPException(503, "Хранилище ключей недоступно.")
    now = int(time.time())
    async with st.atomic():
        doc = await st.find(STORE, owner) or {}
        if doc.get("next_profile", 0) > now:
            raise HTTPException(429, "Повторите проверку через минуту.")
        await st.put(STORE, owner, {**doc, "next_profile": now + INTERVAL})
    person, accounts = await mono.profile(token, owner)
    await _save_profile(owner, token, person, accounts, now, _start(since))


async def _archive(a: dict, items: dict, *, capture_from: int | None = None) -> None:
    for month in {r["day"][:7] for r in items.values()}:
        key = a["key"] + ":" + month
        old = await st.find(CACHE, key) or {}
        rows = old.get("items", {})
        for native, row in items.items():
            if not row["day"].startswith(month):
                continue
            previous = rows.get(native, {}).get("enrichment")
            if capture_from is not None and row["at"] >= capture_from:
                previous = enrichment.import_facts(a["key"], native, a, row, previous)
            rows[native] = {**row, **({"enrichment": previous} if previous else {})}
        await st.put(CACHE, key, {"items": rows})
        closing = {}
        grouped = {}
        for row in rows.values():
            grouped.setdefault(row["day"], []).append(row)
        for day, daily in grouped.items():
            ts = max(r["at"] for r in daily)
            terminal = {r["balance"] for r in daily if r["at"] == ts}
            # JSONB order is undefined. Conflicting balances at the same second
            # cannot establish the closing balance without another observation.
            if len(terminal) != 1:
                closing[day] = (ts, None, True)
                continue
            limits = a.get("limits", {})
            credit = limits.get(day, a["credit"])
            net = Decimal(terminal.pop()) - Decimal(mono.money(credit))
            closing[day] = (ts, format(net, "f"), day not in limits)
        await _points(a, closing)


def _job(doc: dict, now: int):
    live = [(k, a) for k, a in doc["accounts"].items() if a["active"]]
    for k, a in sorted(live, key=lambda x: x[1]["recent"]):
        if not a["recent"] or a["recent"] + max(900, 2 * INTERVAL * len(live)) <= now:
            return k, True, max(doc["since"], now - mono.WINDOW, a["recent"] - 86400), now
    for k, a in sorted(live, key=lambda x: -x[1]["cursor"]):
        if a["cursor"] >= doc["since"]:
            end = a["cursor"]
            return k, False, max(doc["since"], end - mono.WINDOW), end
    return None


async def tick(owner: str, now: int) -> None:
    async with st.atomic():
        doc = await st.find(STORE, owner)
        if not doc or not doc.get("encrypted") or doc.get("due", 0) > now:
            return
        profile = doc["profile"] + 3600 <= now and doc.get("next_profile", 0) <= now
        job = _job(doc, now)
        if not profile and not job:
            return
        doc["due"] = now + INTERVAL
        if profile:
            doc["next_profile"] = now + INTERVAL
        await st.put(STORE, owner, doc)
    secrets = _vault(doc)
    if profile:
        person, accounts = await mono.profile(secrets["token"], owner)
        await _save_profile(owner, secrets["token"], person, accounts, now, doc["since"])
        return
    key, recent, start, end = job
    account = {**doc["accounts"][key], "key": key, "ref": secrets["refs"][key]}
    items, cursor = await mono.statement(secrets["token"], account, start, end)
    async with st.atomic():
        current = await st.require(STORE, owner)
        if current["encrypted"] != doc["encrypted"] or current["due"] != doc["due"]:
            return
        a = current["accounts"][key]
        capture_from = None
        if owner == "self" and recent and os.environ.get("VERA_FINANCE_MONO_ENRICHMENT", "0") == "1":
            # Opt in for newly arriving operations only; neither activate an old import nor backfill.
            capture_from = a.setdefault("enrichment_from", now)
        await _archive(account, items, capture_from=capture_from)
        if recent:
            if not a["recent"] or cursor >= start or a["recent"] < start:
                a["cursor"] = cursor
            a["recent"] = now
        else:
            a["cursor"] = cursor
        await st.put(STORE, owner, {**current, "retry": False, "last": now})


async def loop() -> None:
    while True:
        for owner in mono.OWNERS:
            try:
                await tick(owner, int(time.time()))
            except Exception:
                # No exception payload or account identifiers in logs or API responses.
                with suppress(Exception):
                    async with st.atomic():
                        doc = await st.find(STORE, owner)
                        if doc:
                            await st.put(STORE, owner, {**doc, "retry": True, "due": int(time.time()) + 300})
        await asyncio.sleep(15)
