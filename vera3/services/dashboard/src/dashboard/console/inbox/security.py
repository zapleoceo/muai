"""Уведомления безопасности от бирж: пометка в документе решения и подсказка по журналу действий.

Ничего не решает и не закрывает: письмо идёт прежним путём (модель, карточка, память), а в его
документ решения добавляется `security` — по нему лента пульта показывает тревогу и кнопку
«Это ожидаемо», а копия в `inbox_items` получает kind=security, reaction=security_alert
(миграция 092). Подсказка «похоже на действие #N» берётся из журнала (owner_actions.hint_for).
"""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import re
from dataclasses import dataclass

from vera_shared.inbox import owner_actions

from dashboard.console.inbox import repo
from dashboard.console.inbox.policy import Row
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
# Домен отправителя → система журнала. Только биржи: обычная почта github/google не затрагивается.
SENDERS = {"bybit.com": "bybit", "binance.com": "binance", "okx.com": "okx"}
# Тема письма → действие (первое совпадение).
SUBJECTS = (
    (re.compile(r"api.{0,30}(?:creat|создан)", re.IGNORECASE), "api_key_created"),
    (re.compile(r"api.{0,30}(?:chang|modif|updat|измен|обнов)", re.IGNORECASE), "api_settings_changed"),
    (re.compile(r"whitelist|белый список", re.IGNORECASE), "withdrawal_whitelist_changed"),
    (re.compile(r"new (?:device|login|sign.?in)|новое устройство|новый вход", re.IGNORECASE), "login_new_device"),
    (re.compile(r"password (?:chang|reset)|пароль.{0,20}измен", re.IGNORECASE), "password_changed"),
    (re.compile(r"(?:2fa|two.factor|authenticator).{0,30}(?:chang|disabl|enabl|измен)", re.IGNORECASE),
     "two_factor_changed"),
)
_FROM = re.compile(r"[\w.+-]+@([\w.-]+)")
_IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


@dataclass(frozen=True)
class Notice:
    system: str
    account: str
    action: str
    params: dict[str, str]


def notice(row: Row) -> Notice | None:
    """Письмо безопасности от известной биржи; всё прочее не затрагивается."""
    if row["source"] != "gmail" or not row.get("account"):
        return None
    meta = row["meta"] or {}
    sender = _FROM.search(str(meta.get("from") or ""))
    domain = sender.group(1).lower() if sender else ""
    system = next((name for host, name in SENDERS.items()
                   if domain == host or domain.endswith("." + host)), None)
    action = next((act for pattern, act in SUBJECTS if pattern.search(str(meta.get("subject") or ""))), None)
    if not system or not action:
        return None
    params: dict[str, str] = {}
    if found := _IP.search(row.get("content") or ""):
        with contextlib.suppress(ValueError):
            params["ip"] = str(ipaddress.ip_address(found.group(0)))
    return Notice(system, str(row["account"]).strip().lower(), action, params)


HINT_SECONDS = 1.5


async def annotate(row: Row, result: Row, budget: float = HINT_SECONDS) -> None:
    """Добавить к результату разбора пометку security; маршрут и решение остаются как были.

    `budget` — сколько секунд из общего срока решения можно потратить на журнал и документ.
    """
    found = notice(row)
    if not found:
        return
    mark = {"system": found.system, "account": found.account, "action": found.action,
            "params": found.params, "hint": None}
    # Закрытое владельцем письмо не получает тревогу обратно при повторном разборе: читаем до
    # подсказки и вне её бюджета (поздний повтор иначе остался бы без бюджета и потерял признак).
    try:
        previous = await st.find(repo.RECEIPT, str(row["id"]))
        if isinstance((previous or {}).get("security"), dict) and previous["security"].get("expected"):
            mark["expected"] = True
    except Exception:
        log.warning("previous receipt unreadable", exc_info=True)
    try:
        async with asyncio.timeout(max(0.05, min(budget, HINT_SECONDS))):
            mark["hint"] = await owner_actions.hint_for(
                event_id=int(row["id"]), system=found.system, account=found.account,
                action=found.action, params=found.params,
                received_at=row.get("received_at") or row["at"])
    except Exception:
        # Журнал не развёрнут (092), недоступен или медлит: пометка без подсказки, разбор не страдает.
        log.warning("owner_actions hint skipped", exc_info=True)
    result["security"] = mark
