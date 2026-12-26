"""Состояние чтения Poster словами: свежо, не удалось, прочитано не всё."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from vera_shared.finance.deposit_repo import CHARGED

from dashboard.console.finance import poster

FRESH = timedelta(hours=3)  # как LINK_AGE в finance-unified.js: источник читается раз в час


def fresh(row: dict | None) -> bool:
    return bool(row and row["last_ok_at"] and row["last_attempt_at"] <= row["last_ok_at"]
                and datetime.now(UTC).replace(tzinfo=None) - row["last_ok_at"] < FRESH)


def read_status(row: dict | None, rows: list[dict] | None = None, *ops: str) -> str:
    """«Прочитано» — только свежее удачное чтение без пропусков, давшее хотя бы одну запись. Всё прочее — «неизвестно»."""
    if row is None:
        return "неизвестно, ещё не читалось"
    if not fresh(row):
        code = f" (код {row['ret_code']})" if row["ret_code"] is not None else ""
        reason = f"чтение не удалось{code}" if not row["last_ok_at"] or row["last_attempt_at"] > row["last_ok_at"] else "давно не читалось"
        return f"неизвестно, {reason}" + (", показаны прежние данные" if row["last_ok_at"] else "")
    count = str(row.get("ret_msg") or "").removeprefix("skipped:")
    if count.isdigit() and count != "0":
        return f"неизвестно, прочитано не всё: не разобрано записей {count}"
    if ops and not has(rows or [], *ops):
        return "неизвестно, Poster не вернул ни одной записи"
    return "прочитано"


def has(rows: list[dict], *ops: str) -> bool:
    return any(r["op"] in ops for r in rows)


def covers(row: dict | None, end: datetime) -> bool:
    return fresh(row) and row["last_ok_at"].replace(tzinfo=UTC) >= end


def flow_status(op: str, row: dict | None, rows: list[dict], owners: dict) -> str:
    text = read_status(row, rows, op) if poster.reads(op) else "неизвестно, чтение не настроено"
    waiting = sum(r["op"] == op and r["state"] == CHARGED and owners[r["id"]].mine is None for r in rows)
    return text + (f", нужно подтвердить: {waiting}" if waiting else "")
