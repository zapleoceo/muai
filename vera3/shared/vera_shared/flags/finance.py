"""Переключатели Финансов и Финансиста."""
from __future__ import annotations

from vera_shared.flags.spec import Flag

_PULT = ("dashboard",)
_BOTH = ("dashboard", "finance")

FLAGS = (
    Flag("FINANCE_SYNC", "mode", "inproc", "Где идёт синхронизация Mono и Bybit: Пульт или vera3-finance", _BOTH,
         ("inproc", "service")),
    Flag("FINANCE_READ", "mode", "pg_fallback", "Откуда читать ручные записи", _PULT, ("kv", "shadow", "pg_fallback"),
         until="2027-03-31"),
    Flag("FINANCE_FEED", "toggle", "on", "Лента операций в Пульте", _PULT),
    Flag("FINANCE_INBOX", "toggle", "on", "Операции попадают во Входящие", _PULT),
    Flag("FINANCE_EXPLAIN", "toggle", "off", "Объяснения операций", _BOTH),
    Flag("FINANCE_BYBIT_LEDGER", "toggle", "off", "История биржи Bybit в цикле Пульта", _PULT),
    Flag("FINANCE_BYBIT_FUNDING_PAY", "toggle", "on", "Bybit Pay: только funding_pay в цикле Пульта", _PULT),
    Flag("FINANCE_BYBIT_BACKFILL_DAYS", "number", "365", "Глубина истории Bybit, дней", _BOTH),
    Flag("FINANCE_OBLIGATIONS_IMPORT", "mode", "dry-run", "Разовый перенос обязательств", _PULT, ("dry-run", "apply"),
         until="2027-03-31"),
    Flag("VERA_FINANCE_CALENDAR_NIGHTLY", "toggle", "off", "Ночной пересчёт финансового календаря", _PULT, deployed="1"),
    Flag("FINANCIER", "toggle", "on", "Агент Финансист", _PULT),
    Flag("FINANCIER_BACKLOG", "toggle", "on", "Финансист разбирает старые операции", _PULT),
    Flag("FINANCIER_NIGHT_HOUR", "number", "3", "Час ночного прохода Финансиста", _PULT),
    Flag("D3_RECEIPTS", "toggle", "off", "Разрешает записать связи чеков", (),
         gaps={"скриптам": "задаётся в команде `scripts/finance_receipt_match.py`"}),
)
