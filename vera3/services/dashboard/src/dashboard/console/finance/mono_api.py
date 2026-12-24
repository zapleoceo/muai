"""Private dashboard endpoint. Token validation errors never echo submitted data."""
from __future__ import annotations

import re
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from vera_shared.finance.scope import is_own

from dashboard.console import actions
from dashboard.console.finance import ledger, mono, mono_sync
from dashboard.console.studio_team import state as st

router = APIRouter()


@router.post("/mono/connect", dependencies=[Depends(actions.require_same_origin)])
async def connect_mono(request: Request) -> dict:
    try:
        body = await request.json()
        owner = body["owner"]
        token = body["token"].strip()
        since = date.fromisoformat(body["since"])
        if (owner not in mono.OWNERS or body.get("consent") is not True or not date(2017, 1, 1) <= since <= ledger.today()
                or not re.fullmatch(r"[A-Za-z0-9_=.-]{20,512}", token)):
            raise ValueError
    except (TypeError, AttributeError, ValueError, KeyError):
        raise HTTPException(422, "Проверьте владельца, согласие, дату и персональный токен mono.") from None
    try:
        await mono_sync.connect(owner, token, since)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, "Не удалось проверить профиль mono. Проверьте токен и повторите через минуту.") from None
    return {"connected": True}


@router.get("/mono")
async def mono_month(month: str = "") -> dict:
    first, _ = ledger.period(month)
    period = first.strftime("%Y-%m")
    result = []
    for owner, title in mono.OWNERS.items():
        doc = await st.find(mono_sync.STORE, owner) or {}
        accounts = []
        for key, row in doc.get("accounts", {}).items():
            doc_month = await st.find(mono_sync.CACHE, key + ":" + period) or {}
            entries = sorted(doc_month.get("items", {}).values(), key=lambda x: x["at"], reverse=True)
            accounts.append({"account": row["account"], "currency": row["currency"], "active": row["active"],
                             "credit": mono.money(row["credit"]), "net": row["net"],
                             "since": datetime.fromtimestamp(row["cursor"] + 1, st.TZ).date().isoformat()
                             if row["recent"] else None, "complete": row["cursor"] < doc["since"],
                             "last": row["recent"], "items": entries})
        result.append({"owner": owner, "own": is_own({**doc, "id": owner}), "title": title, "accounts": accounts, "retry": doc.get("retry", False),
                       "profile": doc.get("profile"), "connected": bool(doc.get("encrypted"))})
    # Partial statement extracts are evidence only, never ledger movements or balances.
    evidence = []
    current = {(p["owner"], a["currency"], tx["day"], tx["amount"])
               for p in result for a in p["accounts"] for tx in a["items"]}
    for doc in await st.rows("finance_mono_extract"):
        entries = []
        for tx in doc["items"]:
            if tx["day"].startswith(period):
                match = (doc["owner"], doc["currency"], tx["day"], tx["amount"]) in current
                entries.append({"day": tx["day"], "amount": tx["amount"], "possible_duplicate": match})
        evidence.append({"start": doc["start"], "end": doc["end"], "currency": doc["currency"],
                         "owner": mono.OWNERS.get(doc["owner"], "Владелец не подтверждён"),
                         "items": entries, "count": len(doc["items"])})
    return {"profiles": result, "month": period, "extracts": evidence}
