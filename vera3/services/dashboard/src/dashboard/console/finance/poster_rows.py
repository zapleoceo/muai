"""Строка Poster для экрана: подпись, нужные кнопки, вторая сторона пополнения и подсказка пары."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from vera_shared.finance.deposit_repo import (
    CHARGED,
    DIVIDEND,
    MISSING,
    OP_TYPE,
    ORDER,
    TOPUP,
)

from dashboard.console.finance import own_accounts, poster_names, poster_owner

_METHODS = {"cash": "наличными", "card": "картой", "cash+card": "наличными и картой", "account": "по безналу"}
SPENT = "spent"  # оплата с депозита или наличными: расход владельца, входит в суммы
CASH = own_accounts.CASH
_COUNTED = (None, "bank", "transfer_hint")  # статусы строки банка или журнала, чьи деньги уже двинулись


def _cash_order(row: dict) -> bool:
    """Заказ, оплаченный наличными: других следов у этих денег нет, расход считается здесь. Карту считает её банк."""
    return row["op"] == ORDER and row["method"] == "cash" and str(row["day"]) >= row.get("cash_since", "")


def _note(op: str, row: dict, mine: bool | None, cash: bool) -> str:
    if row["state"] == MISSING:
        return "Неизвестно: Poster больше не показывает эту операцию, но и не отметил её удалённой"
    if row["state"] != CHARGED:
        return "Чек отменён или изменён, списания нет" if op == OP_TYPE else "Отменено или изменено в Poster"
    how = _METHODS.get(row["method"] or "", "способ неизвестен")
    if mine is None:
        return "Нужно подтвердить"
    if not mine:
        return "Не ваша операция · нигде не учтена"
    return {OP_TYPE: "Оплата с депозита · расход",
            ORDER: "Заказ без оплаты" if row["method"] == "free" else "Заказ оплачен наличными · расход" if cash else f"Заказ оплачен: {how} · справочно, в расходы не входит",
            TOPUP: f"Депозит: {how} · перевод между своими деньгами, в доходы и расходы не входит",
            DIVIDEND: f"Дивиденды: {how} · справочно, в доходы не входит"}[op]


def _review(row: dict, owner: poster_owner.Owner) -> str:
    """Какие кнопки нужны: pending — вопрос, auto — своя по правилу, rejected — отказ против правила, decided — решение."""
    if row["op"] not in (TOPUP, DIVIDEND):
        return ""
    if owner.rule and owner.mine:
        return "auto" if row["state"] == CHARGED else ""
    if owner.mine is None:
        return "pending" if row["state"] == CHARGED else ""
    return "rejected" if owner.rule else "decided"


def item(row: dict, owner: poster_owner.Owner) -> dict:
    op, amount, mine = row["op"], Decimal(str(row["amount"])), owner.mine
    live, unknown = row["state"] == CHARGED, row["state"] == MISSING or row["state"] == CHARGED and mine is None
    cafe = op in (TOPUP, DIVIDEND)
    cash = _cash_order(row)
    title, note = row["description"], _note(op, row, mine, cash)
    # Purpose is separately confirmed against the exact source fingerprint by
    # poster_review; it never turns the reference row into a ledger transaction.
    dividend_confirmed = op == DIVIDEND and live and mine is True and amount > 0 and (
        row["proof"] == poster_owner.BY_PAYEE or owner.purpose == "dividend")
    direction = "unknown"
    if op == TOPUP and amount < 0:
        title = f"Снятие с депозита, операция № {row['number']}"
    if op == DIVIDEND and row["proof"] != poster_owner.BY_PAYEE:
        title = f"Операция кафе № {row['number']}"
        if mine and live:
            note = ("Назначение подтверждено для прогноза · справочно, в доходы не входит"
                    if dividend_confirmed else "Назначение выплаты не подтверждено")
    elif live and mine and amount:
        if op == OP_TYPE:
            direction = "expense"
        elif op == TOPUP:
            direction = "transfer"
        else:
            direction = "income" if amount > 0 else "expense"
    reimbursed = (op == TOPUP and live and mine and amount > 0
                  and owner.purpose == "external_reimbursement")
    if reimbursed:
        direction, note = "income", "Внешнее возмещение расходов на депозит · свои наличные и банк не списываются"
    moved = direction == "transfer"
    return {"id": f"deposit:{row['id']}", "movement_day": str(row["day"]), "day": str(row["day"]),
            "account": CASH if cash else poster_names.ACCOUNT if op in (OP_TYPE, TOPUP) else poster_names.CAFE_ACCOUNT, "currency": row["currency"],
            "amount": format(abs(amount), "f"),
            "sign": "" if direction == "unknown" else "+" if amount > 0 else "−",
            "kind": "refund" if reimbursed else op, "purpose": owner.purpose, "title": title, "note": note, "poster_direction": direction,
            "review": "decided" if reimbursed else _review(row, owner),
            "reimbursement_available": op == TOPUP and live and amount > 0,
            "dividend_forecast_confirmed": dividend_confirmed,
            "dividend_confirmation_available": op == DIVIDEND and live and mine is True and amount > 0
            and not dividend_confirmed,
            "seen": poster_owner.fingerprint(row) if cafe else "",
            "account_source": "Poster", "account_owner": "self" if mine else "unknown", "origin": "deposit",
            "status": "unknown" if unknown else "cancelled" if not (live and mine)
            else "received" if reimbursed else SPENT if (op == OP_TYPE or cash) and amount else "reference",
            # Вторая сторона перевода: наличные известны сразу, счёт банка находит `propose`.
            **({"counterpart": CASH if row["method"] == "cash" else "", "unpaired": row["method"] != "cash"} if moved else {})}


def _funds(row: dict, other: dict) -> bool:
    """Списание банка или журнала, которым оплачено пополнение, либо зачисление снятого с депозита."""
    return row["kind"] == TOPUP and other.get("origin") in ("ledger", "statement") and other.get("status") in _COUNTED


def propose(items: list[dict], others: list[dict]) -> list[tuple[dict, dict]]:
    """Пара в банке или журнале: та же сумма, направление и близкий день, без второго варианта.

    У пополнения и снятия такая строка — вторая сторона перевода: пара возвращается, чтобы обзор убрал строку банка из
    списка и из расходов, а строка депозита называет её счёт. Для заказа и дивидендов это только подсказка.
    Перевод не подходит: по нему не видно, пришли деньги владельцу или ушли. Владелец обоих счетов подтверждён.
    """
    amounts = defaultdict(list)
    for other in others:
        if (other["kind"] in ("income", "expense") and other["amount"] and not other.get("outside_owner")
                and other.get("account_owner") == "self"):
            amounts[other["currency"], Decimal(other["amount"])].append(other)
    pairs = []
    for row in items:
        if (row.get("poster_direction") == "unknown" or not row["sign"] or row["kind"] in (OP_TYPE, "refund")
                or row["account_owner"] != "self" or row.get("counterpart") == CASH):
            continue
        # Деньги пришли владельцу: выплаченные дивиденды и возврат с депозита.
        kind = "income" if (row["kind"] == DIVIDEND) == (row["sign"] == "+") and row["kind"] != ORDER else "expense"
        cash = row.get("status") == SPENT
        day, days = date.fromisoformat(row["movement_day"]), 0 if cash else 3 if row["kind"] == DIVIDEND else 1
        pairs += [(row, other) for other in amounts[row["currency"], Decimal(row["amount"])]
                  if other["kind"] == kind and (not cash or other.get("account") == CASH)
                  and abs((date.fromisoformat(other["movement_day"]) - day).days) <= days]
    uses = Counter(id(one) for pair in pairs for one in pair)
    absorbed = []
    for row, other in pairs:
        if uses[id(row)] != 1 or uses[id(other)] != 1:
            continue
        row["match"] = other["id"]
        if _funds(row, other):
            row.update(counterpart=other.get("account") or other["title"], unpaired=False,
                       funded={"title": other["title"], "day": other["movement_day"]}, keys=other.get("keys", []))
            absorbed.append((row, other))
        elif row.get("status") == SPENT:
            row.update(status="reference", note=f"Заказ оплачен наличными · уже записан в журнале: {other['title']}, {other['movement_day']}")
        else:
            row["note"] += f" · возможно, та же операция: {other['title']}, {other['movement_day']}"
    return absorbed
