"""Read-only overview of retained finance data; never calls a bank or posts."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256

from dashboard.console.finance import balances, bybit, bybit_sync, ledger, mono_sync
from dashboard.console.studio_team import state as st


def posted_operations(rows: list[dict], through: str) -> list[dict]:
    start = date.fromisoformat(through)
    return [
        {**row, "movement_day": actual, "origin": "ledger"}
        for record in rows if record.get("kind") and not record.get("archived") and not record.get("reopened")
        for row in ledger._occurrences(record, start)
        if row["kind"] not in ("budget", "opening")
        if (actual := row.get("settled") if row["kind"] in ledger.PLANS else row["day"])
        and actual <= through
    ]


def statement_key(account_key: str, provider_id: str) -> str:
    return sha256(f"mono:v1:{account_key}:{provider_id}".encode()).hexdigest()


def matches_statement(row: dict, key: str, account: dict, tx: dict) -> bool:
    # Historic notification fingerprints do not establish statement identity.
    return (row.get("proof") == "mono:v1:" + key and row["account"] == account["account"]
            and row["currency"] == account["currency"] and row["movement_day"] == tx["day"]
            and row["kind"] in ("expense", "income", "refund")
            and (row["kind"] == "expense") == tx["amount"].startswith("-")
            and Decimal(row["amount"]) == abs(Decimal(tx["amount"])))


async def read(before_day: str = "", before_id: str = "") -> dict:
    rows = [row for row in await st.rows(ledger.STORE) if row.get("kind")]
    settings = await st.rows(balances.STORE)
    today = ledger.today()
    through = today.isoformat()
    operations = posted_operations(rows, through)
    posted_ids = {row["id"] for row in rows}
    mono_docs = await st.rows(mono_sync.STORE)
    # Archive keys are derived only from registered self-owned accounts.
    non_owned = {key for doc in mono_docs if doc["id"] != "self" for key in doc.get("accounts", {})}
    settings = [{**doc, "snapshots": [p for p in doc.get("snapshots", []) if p.get("mono") not in non_owned]}
                for doc in settings]
    owned = {
        key: account for doc in mono_docs if doc["id"] == "self"
        for key, account in doc.get("accounts", {}).items()
    }
    connections = []
    coverage = [{"source": "Mono", "status": "Назначение счёта не подтверждено или выписка не загружена."}]
    if owned:
        connections.extend({"account": account["account"], "currency": account["currency"], "connection": "Mono",
                            "contact": doc.get("last") or doc.get("profile")}
                           for doc in mono_docs if doc["id"] == "self"
                           for account in doc.get("accounts", {}).values())
        coverage = [
            {"source": account["account"], "status": (
                "Загружено от заданной даты подключения; ранее история не проверена."
                if account.get("cursor", 0) < doc.get("since", 0) else "Выписка догружается; возможны пропуски."
            ), "last": account.get("recent")}
            for doc in mono_docs if doc["id"] == "self"
            for account in doc.get("accounts", {}).values()
        ]
    registered = {
        key: (doc["id"], account) for doc in mono_docs for key, account in doc.get("accounts", {}).items()
    }
    proven = defaultdict(list)
    for row in operations:
        proof = row.get("proof") or ""
        if proof.startswith("mono:v1:"):
            proven[proof].append(row)
    for doc in await st.rows(mono_sync.CACHE):
        key, _, _ = doc["id"].rpartition(":")
        if key not in registered:
            continue
        owner, account = registered[key]
        for native, tx in doc.get("items", {}).items():
            if tx["day"] > through:
                continue
            stamp = statement_key(key, native)
            links = proven.get("mono:v1:" + stamp, [])
            linked = links[0] if len(links) == 1 else None
            if linked and not tx.get("hold") and (tx.get("enrichment") or {}).get("status") != "conflict" and matches_statement(linked, stamp, account, tx):
                linked["statement_verified"] = True
                continue
            facts = tx.get("enrichment") or {}
            missing = list(facts.get("missing", [])) if owner == "self" else []
            if links and owner == "self":
                missing.append("связь с записью журнала")
            operations.append({
                "missing_fields": missing,
                "id": "statement:" + stamp, "movement_day": tx["day"], "day": tx["day"],
                "account": account["account"], "currency": account["currency"],
                "amount": tx["amount"].lstrip("-+"), "kind": "expense" if tx["amount"].startswith("-") else "income",
                "title": "Операция из выписки Mono", "origin": "statement", "outside_owner": owner != "self",
                "status": "hold" if tx.get("hold") else "transfer_hint" if tx.get("transfer") else "bank",
            })
    if any(owner != "self" for owner, _ in registered.values()):
        coverage.append({"source": "Mono · другой владелец",
                         "status": "Выписка доступна в истории, но не входит в ваш баланс."})
    coverage.append({"source": "BIDV", "status": "Полнота выписки в этом пульте не подтверждена."})
    scope = bybit.account_scope()
    coverage.append({"source": "Bybit", "status": (
        "Виден только сохранённый диапазон операций карты; не полная выписка всех активов."
        if scope else "Сохранённый диапазон операций не подтверждён."
    )})
    if scope:
        status = await bybit_sync.status()
        connections.append({"account": "Bybit", "currency": "USD", "connection": "Bybit",
                            "contact": status.get("last_sync") if status.get("scope") == "all"
                            and not status.get("errors") else None})
        for doc in await st.rows(bybit_sync.STORE):
            if not doc["id"].startswith(scope + "/"):
                continue
            for key, tx in doc.get("items", {}).items():
                if key in posted_ids or tx["day"] > through:
                    continue
                operations.append({**{k: tx[k] for k in ("id", "day", "amount", "currency", "kind", "title")},
                                   "account": "Bybit", "movement_day": tx["day"], "origin": "candidate"})

    dates = [date.fromisoformat(row["day"]) for row in rows if row.get("day")]
    dates.extend(date.fromisoformat(point["day"]) for doc in settings for point in doc.get("snapshots", []))
    initial = min([today, *dates])
    chart = balances.timeline(rows, settings, "", bounds=(initial, today + timedelta(days=1)), confirmed=True)
    operations.sort(key=lambda x: (x["movement_day"], x["id"]), reverse=True)
    seen = {(a["account"].casefold(), a["currency"]) for a in connections}
    for currency, group in chart["currencies"].items():
        for account in group["accounts"]:
            key = (account["account"].casefold(), currency)
            if key not in seen:
                connections.append({"account": account["account"], "currency": currency,
                                    "connection": None, "contact": None})
                seen.add(key)
    limit = 500
    names = sorted({r[k] for r in operations for k in ("account", "target") if r.get(k)})
    if before_day and before_id:
        operations = [r for r in operations if (r["movement_day"], r["id"]) < (before_day, before_id)]
    page = operations[:limit]
    return {"balances": chart, "items": page, "coverage": coverage,
            "connections": connections, "accounts": names,
            "next": {"before_day": page[-1]["movement_day"], "before_id": page[-1]["id"]}
            if len(operations) > limit else None}
