"""Read-only overview of retained finance data; never calls a bank or posts."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256

from vera_shared.finance import deposit_repo
from vera_shared.finance import scope as personal

from dashboard.console.finance import (
    account_identity,
    account_origin,
    balances,
    balances_usd,
    bybit,
    bybit_sync,
    evidence_links,
    feed_rows,
    ledger,
    mono_sync,
    own_accounts,
    own_transfers,
    poster,
    poster_names,
    poster_overview,
    poster_rows,
    same_purchase,
    statement_twins,
)
from dashboard.console.finance.account_identity import account_id as account_id
from dashboard.console.studio_team import finance_read as fr
from dashboard.console.studio_team import state as st


def statement_key(account_key: str, provider_id: str) -> str:
    return sha256(f"mono:v1:{account_key}:{provider_id}".encode()).hexdigest()


def account_options(operations: list[dict], identities: account_identity.Index | None = None) -> list[dict]:
    identities = identities or account_identity.Index(operations)
    options = {}
    for row in operations:
        for field, owner, unit, name in account_identity.sides(row):
            ident = identities.resolve(row, field, owner, unit, name)
            if ident is None:
                row.pop(f"{field}_id", None)
                continue
            row[f"{field}_id"] = ident
            options[ident] = {"id": ident, "name": name, "currency": unit, "owner": owner,
                              "source": row.get("account_source", "Журнал") if field == "account" or row.get("status") == own_transfers.STATUS and name != own_accounts.CASH else "Журнал"}
    return sorted(options.values(), key=lambda x: (x["name"].casefold(), x["currency"], x["source"], x["id"]))


def matches_statement(row: dict, key: str, account: dict, tx: dict) -> bool:
    # Historic notification fingerprints do not establish statement identity.
    return (row.get("proof") == "mono:v1:" + key and row["account"] == account["account"]
            and row["currency"] == account["currency"] and row["movement_day"] == tx["day"]
            and row["kind"] in ("expense", "income", "refund", *ledger.PLANS)
            and (row["kind"] in ("expense", "bill", "payable")) == tx["amount"].startswith("-")
            and Decimal(row["amount"]) == abs(Decimal(tx["amount"])))


def owned(row: dict) -> bool:
    return all(row.get(who) in (None, "self") for who in ("payer", "account_owner"))


def verified_by(records: list[dict], key: str, account: dict, tx: dict, own: bool) -> dict | None:
    """Запись, которая заменяет операцию банка: совпали все её поля и владелец. Ещё одна такая же — повтор (`copy`).
    Связь есть, а данные или владелец другие — расхождение (`conflict`): строка остаётся со своей суммой, решает человек."""
    here = [r for r in records if r.get("repeat") != "monthly" or r["movement_day"] == tx["day"]]
    same = [r for r in here if owned(r) == own and matches_statement(r, key, account, tx)]
    for row in here:
        if not any(row is r for r in same):
            row["conflict"] = True
    for row in same[1:]:
        row["copy"] = True
    return same[0] if same else None


async def read(before_day: str = "", before_id: str = "", *, limit: int | None = 500, named: bool = False,
               review_only: bool = False, balance_days: int | None = None) -> dict:
    """`named`: дописать строкам получателя и разбор из ленты операций и добавить операции, которых нет в журнале."""
    rows = [row for row in await fr.rows(ledger.STORE) if row.get("kind")]
    settings = await st.rows(balances.STORE)
    today = ledger.today()
    through = today.isoformat()
    given = await same_purchase.known(rows)
    operations = ledger.posted(rows, through)
    posted_ids = {row["id"] for row in rows}
    mono_docs = await st.rows(mono_sync.STORE)
    # Archive keys are derived only from registered self-owned accounts.
    non_owned = {key for doc in mono_docs if not personal.is_own(doc) for key in doc.get("accounts", {})}
    settings = [{**doc, "snapshots": [p for p in doc.get("snapshots", []) if p.get("mono") not in non_owned]}
                for doc in settings]
    confirmed = personal.confirmed_refs(mono_docs, "")  # тот же контур, что у Входящих (F4)
    owned = {
        key: account for doc in mono_docs if personal.is_own(doc)
        for key, account in doc.get("accounts", {}).items() if "mono:" + key in confirmed
    }
    connections = []
    coverage = [{"source": "Mono", "status": "Назначение счёта не подтверждено или выписка не загружена."}]
    if owned:
        connections.extend({"account": account["account"], "currency": account["currency"], "connection": "Mono",
                            "contact": doc.get("last") or doc.get("profile"), "error": account_origin.mono_error(doc, account)}
                           for doc in mono_docs if personal.is_own(doc)
                           for account in doc.get("accounts", {}).values())
        coverage = [
            {"source": account["account"], "status": (
                "Загружено от заданной даты подключения; ранее история не проверена."
                if account.get("cursor", 0) < doc.get("since", 0) else "Выписка догружается; возможны пропуски."
            ), "last": account.get("recent")}
            for doc in mono_docs if personal.is_own(doc)
            for account in doc.get("accounts", {}).values()
        ]
    registered = {
        key: (personal.is_own(doc), account) for doc in mono_docs for key, account in doc.get("accounts", {}).items()
    }
    proven = defaultdict(list)
    for row in sorted(operations, key=lambda r: r["id"]):
        if row.get("proof", "").startswith("mono:v1:"):
            proven[row["proof"]].append(row)
    legs = []
    for doc in await st.rows(mono_sync.CACHE):
        key, _, _ = doc["id"].rpartition(":")
        if key not in registered:
            continue
        own, account = registered[key]
        for native, tx in doc.get("items", {}).items():
            if tx["day"] > through:
                continue
            stamp = statement_key(key, native)
            records = [] if tx.get("hold") else proven.get("mono:v1:" + stamp, [])
            if linked := verified_by(records, stamp, account, tx, own):
                linked.update(statement_verified=True, account_id=account_id("mono", key), account_source="Mono",
                              keys=["mono:" + native])
                continue
            operations.append({
                "id": "statement:" + stamp, "movement_day": tx["day"], "day": tx["day"],
                "account": account["account"], "currency": account["currency"],
                "account_id": account_id("mono", key), "account_source": "Mono", "account_owner": "self" if own else "other",
                "amount": tx["amount"].lstrip("-+"), "kind": "expense" if tx["amount"].startswith("-") else "income",
                "title": "Операция из выписки Mono", "origin": "statement", "outside_owner": not own,
                "status": "hold" if tx.get("hold") else "transfer_hint" if tx.get("transfer") else "bank",
                "keys": ["mono:" + native], **({"conflict": True} if any(r.get("conflict") for r in records) else {}),
            })
            if (own and not tx.get("hold") and tx["day"] >= given.active_day and tx["amount"].startswith("-")
                    and own_accounts.withdrawn(tx.get("description"), atm=bool(tx.get("atm")))):
                operations[-1].update(kind="transfer", title="Снятие наличных", status=own_transfers.STATUS, target=own_accounts.CASH,
                                      target_currency=account["currency"], target_amount=operations[-1]["amount"])
            elif own and tx.get("at") and not tx.get("hold"):
                legs.append(own_transfers.Leg(operations[-1], "mono:" + native, tx))
    operations = await own_transfers.fold(operations, legs)
    if not all(own for own, _ in registered.values()):
        coverage.append({"source": "Mono · другой владелец",
                         "status": "Выписка доступна в истории, но не входит в ваш баланс."})
    coverage.append({"source": "BIDV", "status": (
        "Остатки показаны на подтверждённые даты. Операции из уведомлений доступны по мере сверки. "
        "Дни без подтверждённого остатка остаются пустыми."
    )})
    scope = bybit.account_scope()
    coverage.append({"source": "Bybit", "status": (
        "Виден только сохранённый диапазон операций карты; не полная выписка всех активов."
        if scope else "Сохранённый диапазон операций не подтверждён."
    )})
    if scope:
        status = await bybit_sync.status()
        connections.append({"account": "Bybit", "currency": "USD", "connection": "Bybit",
                            "contact": status.get("last_sync") if status.get("scope") == "all"
                            and not status.get("errors") else None, "error": account_origin.bybit_error(status)})
        months = [doc for doc in await st.rows(bybit_sync.STORE) if doc["id"].startswith(scope + "/")]
        answered = await bybit_sync.confirmed(tx for doc in months for tx in doc.get("items", {}).values())
        for doc in months:
            for key, tx in doc.get("items", {}).items():
                if key in posted_ids or tx["day"] > through:
                    continue
                operations.append({**{k: tx[k] for k in ("id", "day", "amount", "currency", "kind", "title", "proof") if k in tx},
                                   "account": "Bybit", "account_id": account_id("bybit", scope), "account_source": "Bybit",
                                   "movement_day": tx["day"], "origin": "candidate", **answered.get(key, {})})
        for row in operations:
            if row["id"].startswith("bybit-") and row.get("proof"):
                row["keys"] = [bybit_sync.HASH + row["proof"]]

    if poster.requested():
        charges, connected, reading = await poster_overview.overview(through)
        # Списание, которым пополнен депозит, — половина перевода: расходом остаётся оплата с депозита.
        funded = poster_rows.propose(charges, operations)
        account_options([bank for _, bank in funded])
        for topup, bank in funded:
            topup["counterpart_id"] = bank.get("account_id", "")
        absorbed = {id(bank) for _, bank in funded}
        operations = [row for row in operations if id(row) not in absorbed]
        cafe = {name: account_id("poster", poster.account_scope() + tail)
                for name, tail in ((poster_names.ACCOUNT, ""), (poster_names.CAFE_ACCOUNT, deposit_repo.CAFE))}
        # «Наличные» — общий счёт журнала: номер ему даёт `account_options`.
        operations.extend({**row, **({"account_id": cafe[row["account"]]} if row["account"] in cafe else {})} for row in charges)
        connections.extend(connected)
        coverage.append(reading)

    dates = [date.fromisoformat(row["day"]) for row in rows if row.get("day")]
    dates.extend(date.fromisoformat(point["day"]) for doc in settings for point in doc.get("snapshots", []))
    initial = min([today, *dates])
    if named:
        await feed_rows.attach(operations, account_id)
    own_accounts.mark(operations, own_accounts.read(rows))
    groups = same_purchase.Groups(operations, given)
    same_purchase.show(groups)
    await evidence_links.show(operations, rows, given.docs)
    statement_twins.mark(groups, given.days)
    # Match exactly the same pairs as the ledger before attaching unanswered feed operations.
    if review_only:
        await feed_rows.attach(operations, account_id, review_only=True)
    skip = groups.silent() | {ledger.ref(row) for row in operations if row.get("copy")}
    chart_start = today - timedelta(days=balance_days) if balance_days is not None else initial
    identities = account_identity.Index([*rows, *operations, *account_identity.keyed_snapshots(settings, through)])
    chart = balances.timeline(rows, settings, "", uncounted=skip, bounds=(chart_start, today + timedelta(days=1)),
                              confirmed=True, latest=balance_days is not None,
                              identities=identities)
    for row in operations:
        row.pop("keys", None)
    for group in chart["currencies"].values():
        group["lines"] = balances.lines(group)
    chart["usd"] = await balances_usd.build(chart)
    operations.sort(key=lambda x: (x["movement_day"], x["id"]), reverse=True)
    seen = {(a["account"].casefold(), a["currency"]) for a in connections}
    for currency, group in chart["currencies"].items():
        for account in group["accounts"]:
            key = (account["account"].casefold(), currency)
            if key not in seen:
                connections.append({"account": account["account"], "currency": currency, "connection": None,
                                    "contact": None, **account_origin.by_hand(account["account"], currency, rows, settings)})
                seen.add(key)
    names = sorted({r[k] for r in operations for k in ("account", "target") if r.get(k)})
    choices = account_options(operations, identities)
    exclusions = {doc["id"]: set(doc.get("excluded", [])) for doc in settings}
    for choice in choices:
        choice["excluded"] = bool({choice["id"], choice["name"].casefold()}
                                  & exclusions.get(choice["currency"], set()))
    if before_day and before_id:
        operations = [r for r in operations if (r["movement_day"], r["id"]) < (before_day, before_id)]
    page = operations[:limit]
    return {"balances": chart, "items": page, "coverage": coverage,
            "connections": connections, "accounts": names, "account_options": choices,
            "next": {"before_day": page[-1]["movement_day"], "before_id": page[-1]["id"]}
            if limit and len(operations) > limit else None}
