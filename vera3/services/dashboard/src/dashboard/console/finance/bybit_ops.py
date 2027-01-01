"""Bybit V5 history rows → operations of fin_transactions. Addresses and tags are never kept."""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal

from vera_shared.finance.repo import Operation

from dashboard.console.studio_team import state as st

Parser = Callable[[dict], Operation | None]


def _moment(value: object) -> datetime:
    number = int(str(value))
    # Exchange records carry seconds, everything else milliseconds.
    seconds = number / 1000 if number > 10**11 else number
    return datetime.fromtimestamp(seconds, UTC)


def _decimal(value: object) -> Decimal:
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError
    return amount


def _keep(row: dict, *names: str) -> dict:
    return {name: row[name] for name in names if name in row}


def _op(kind: str, ref: object, at: object, amount: Decimal, currency: object, description: str,
        raw: dict, balance: object = None) -> Operation:
    if not ref:
        raise ValueError
    moment = _moment(at)
    return Operation(
        external_hash=f"bybit-{kind}:{ref}", op_type=kind, at=moment, day=moment.astimezone(st.TZ).date(),
        amount=amount, currency=str(currency or "").upper() or None, description=description,
        balance_after=None if balance in (None, "") else _decimal(balance), raw=raw)


def execution(category: str) -> Parser:
    def parse(row: dict) -> Operation:
        sign = 1 if row["side"] == "Buy" else -1
        raw = _keep(row, "symbol", "side", "orderType", "execType", "execPrice", "execQty", "execValue",
                    "execFee", "feeCurrency", "feeRate", "isMaker", "orderId")
        return _op("execution", row["execId"], row["execTime"], sign * _decimal(row["execQty"]),
                   row["symbol"], f"{category} {row['side']} {row['symbol']}", {**raw, "category": category})
    return parse


def transaction_log(row: dict) -> Operation:
    raw = _keep(row, "type", "transSubType", "category", "symbol", "side", "qty", "size", "fee", "funding",
                "cashFlow", "change", "cashBalance", "tradePrice", "feeRate", "tradeId", "orderId")
    return _op("transaction_log", row["id"], row["transactionTime"], _decimal(row["change"]), row["currency"],
               str(row.get("type") or ""), raw, row.get("cashBalance"))


def deposit(row: dict) -> Operation:
    raw = _keep(row, "coin", "chain", "amount", "status", "depositType", "depositFee", "txID", "successAt")
    return _op("deposit", row["id"], row["successAt"], _decimal(row["amount"]), row["coin"],
               f"deposit {row.get('chain') or ''}".strip(), raw)


def withdrawal(row: dict) -> Operation:
    raw = _keep(row, "coin", "chain", "amount", "withdrawFee", "fee", "tax", "status", "withdrawType", "txID",
                "createTime", "updateTime")
    return _op("withdrawal", row["withdrawId"], row["createTime"], -_decimal(row["amount"]), row["coin"],
               f"withdrawal {row.get('chain') or ''}".strip(), raw)


def transfer(row: dict) -> Operation:
    raw = _keep(row, "coin", "amount", "fromAccountType", "toAccountType", "status")
    return _op("transfer", row["transferId"], row["timestamp"], _decimal(row["amount"]), row["coin"],
               f"{row['fromAccountType']} → {row['toAccountType']}", raw)


def convert(row: dict) -> Operation:
    raw = _keep(row, "fromCoin", "toCoin", "fromAmount", "toAmount", "convertRate", "exchangeRate",
                "exchangeStatus", "accountType")
    at = row.get("createdAt") or row["createdTime"]
    return _op("convert", row["exchangeTxId"], at, -_decimal(row["fromAmount"]), row["fromCoin"],
               f"{row['fromCoin']} → {row['toCoin']}", raw)
