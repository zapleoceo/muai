"""Откуда у счёта данные и нет ли ошибки чтения: подписи под каждым счётом на первой вкладке."""
from __future__ import annotations


def mono_error(doc: dict, account: dict) -> str | None:
    if not account.get("active", True):
        return "Банк больше не отдаёт этот счёт"
    return "Последняя проверка банка не удалась, повторим сами" if doc.get("retry") else None


def bybit_error(status: dict) -> str | None:
    if not status.get("last_sync"):
        return "Сверки ещё не было"
    if status.get("errors"):
        return "Последняя сверка прошла не полностью, подробности в настройке Bybit"
    return "Виден только торговый счёт" if status.get("scope") != "all" else None


def by_hand(name: str, currency: str, rows: list[dict], settings: list[dict]) -> dict:
    """Счёт без прямого подключения: какие источники дали его операции и кто записал остаток."""
    key = name.casefold()
    records = [r for r in rows if not r.get("archived") and not r.get("reopened") and r.get("kind") != "budget"
               and r.get("currency") == currency and (r.get("account") or "Без счёта").casefold() == key]
    typed = any(p["account"].casefold() == key and p.get("provider") in (None, "owner") and not p.get("mono")
                for doc in settings if doc["id"] == currency for p in doc.get("snapshots", []))
    origins = {r.get("source") or "Вручную" for r in records}
    return {"origins": sorted(origins), "typed": typed, "last_operation": max((r["day"] for r in records), default=None)}
