"""Модели, которые разработчик может запустить на своей подписке. Список даёт Брокер, своего здесь нет."""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import HTTPException
from vera_shared.office.executors.broker_config import BrokerWorker
from vera_shared.office.executors.broker_model import version_of

from dashboard.console import broker_models, broker_resources

AWAY = "сейчас недоступна"
OFF, UNTESTED, GONE = "выключена в Брокере", "ещё не проверена в Брокере", "подписка сейчас не отдаёт"


async def _accounts() -> list[dict[str, Any]] | None:
    """None — Брокер не назвал учётки, подписки остаются одной группой на провайдера."""
    try:
        found = (await broker_resources.subscriptions()).get("accounts")
    except HTTPException:
        return None
    return found if isinstance(found, list) else None


def _model(row: dict[str, Any], listed: set[str] | None) -> dict[str, Any]:
    offered = row.get("offered") is not False if listed is None else row["id"] in listed
    why = GONE if not offered else None
    if why is None and row.get("enabled") is not True:
        why = UNTESTED if row.get("source") == "account" else OFF
    return {"name": row["id"].partition("/")[2], "why": why, "free": (row.get("price") or {}).get("kind") == "free"}


def _group(provider: str, rows: list[dict[str, Any]], *, subscription: bool,
           account: dict[str, Any] | None = None) -> dict[str, Any]:
    listing = (account or {}).get("account_models")
    listed = {model["id"] for model in listing["models"]} if listing else None
    return {"provider": provider, "subscription": subscription, "account_id": (account or {}).get("account_id"),
            "account": (account or {}).get("name"),
            "models": sorted((_model(row, listed) for row in rows), key=lambda model: model["name"])}


async def catalog() -> list[dict[str, Any]]:
    """Группы: каждая учётка подписки, затем провайдеры по API. Модели не отбираются."""
    page, accounts = await asyncio.gather(broker_models.broker_model_list(), _accounts())
    # по цене, а не по списку провайдеров: OpenCode Брокер в нём не называет
    subscriptions = {row["provider"] for row in page["models"] if (row.get("price") or {}).get("kind") == "subscription"}
    rows: dict[str, list[dict[str, Any]]] = {}
    for row in page["models"]:
        rows.setdefault(row["provider"], []).append(row)
    groups = []
    for provider in sorted(rows, key=lambda name: (name not in subscriptions, name)):
        paid = provider in subscriptions
        own = [account for account in accounts or [] if account["provider"] == provider] if paid else []
        groups += [_group(provider, rows[provider], subscription=paid, account=account) for account in own or [None]]
    return groups


def runnable(groups: list[dict[str, Any]], provider: str, account_id: str) -> set[str]:
    """Имена моделей, которые запустит разработчик с этой подпиской."""
    return {model["name"] for group in groups
            if group["provider"] == provider and group["account_id"] in (None, account_id)
            for model in group["models"] if model["why"] is None}


def choices(now: BrokerWorker, ready: set[str] | None) -> list[dict[str, Any]]:
    """Строки экрана: основная модель первой, дальше от новых к старым. ready=None — Брокер промолчал.
    Отмеченная раньше модель остаётся в списке с пометкой, даже если запустить её сейчас нельзя."""
    ticked = {now.model, *(now.models if now.models is not None else ready or ())}
    names = sorted((ready or set()) | ticked)
    names.sort(key=version_of, reverse=True)
    names.sort(key=lambda name: name != now.model)
    return [{"name": name, "on": name in ticked, "limit": now.model_limits.get(name, now.max_parallel),
             "why": AWAY if ready is not None and name not in ready else None} for name in names]
