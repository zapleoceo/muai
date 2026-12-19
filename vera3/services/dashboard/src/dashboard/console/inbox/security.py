"""Уведомления безопасности от известных отправителей: разбор письма и сверка с журналом действий.

Живой маршрут (rapid._reaction) вызывает notice() и сверяет результат с owner_actions
(vera_shared.inbox.owner_actions, T1 §4.3). Отправитель — адрес из заголовка письма (gmail),
аккаунт — ящик, в который оно пришло: под тем же именем действие записывают Дуэт и Dot.
"""
from __future__ import annotations

import contextlib
import ipaddress
import os
import re
from dataclasses import dataclass

from vera_shared.inbox import owner_actions

from dashboard.console.inbox.policy import Row

# Домен отправителя → система журнала. Новый сервис — новая строка.
SENDERS = {"bybit.com": "bybit", "binance.com": "binance", "okx.com": "okx",
           "github.com": "github", "accounts.google.com": "google", "google.com": "google"}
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


def auto_expected() -> bool:
    """Авто-закрытие по журналу. По умолчанию выключено: без него каждое уведомление ждёт владельца."""
    return os.getenv("OWNER_ACTIONS_AUTO_EXPECTED", "").strip().lower() in ("1", "true", "on", "yes")


@dataclass(frozen=True)
class Notice:
    system: str
    account: str
    action: str
    params: dict[str, str]
    authenticated: bool = False  # провайдер подтвердил домен отправителя (meta.auth_from)


def notice(row: Row) -> Notice | None:
    """Письмо безопасности от известного отправителя; всё прочее идёт обычным путём."""
    if row["source"] != "gmail" or not row.get("account"):
        return None
    meta = row["meta"] or {}
    sender = _FROM.search(str(meta.get("from") or ""))
    domain = sender.group(1).lower() if sender else ""
    system = next((name for host, name in SENDERS.items()
                   if domain == host or domain.endswith("." + host)), None)
    subject = str(meta.get("subject") or "")
    action = next((act for pattern, act in SUBJECTS if pattern.search(subject)), None)
    if not system or not action:
        return None
    params: dict[str, str] = {}
    if found := _IP.search(row.get("content") or ""):
        with contextlib.suppress(ValueError):
            params["ip"] = str(ipaddress.ip_address(found.group(0)))
    # Заявленный From подделывается: закрывать уведомление можно только при подтверждении провайдера.
    authenticated = str(meta.get("auth_from") or "").lower() == domain
    return Notice(system, str(row["account"]).strip().lower(), action, params, authenticated)


async def reconcile(row: Row, found: Notice) -> dict:
    """Результат для receipt: expected при совпадении с журналом, иначе security_alert."""
    if not auto_expected():
        return {"route": "memory", "reaction": "security_alert", "owner_action_id": None,
                "reason": "авто-закрытие выключено (OWNER_ACTIONS_AUTO_EXPECTED): проверить вручную"}
    if not found.authenticated:
        return {"route": "memory", "reaction": "security_alert", "owner_action_id": None,
                "reason": "отправитель не подтверждён почтовым провайдером (DMARC/DKIM): проверить вручную"}
    at = row.get("received_at") or row["at"]
    verdict = await owner_actions.classify(system=found.system, account=found.account,
                                           action=found.action, params=found.params, at=at)
    return {"route": "memory", "reaction": verdict.reaction, "reason": verdict.reason,
            "owner_action_id": verdict.owner_action_id}
