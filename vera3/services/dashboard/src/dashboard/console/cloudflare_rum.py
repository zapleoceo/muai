"""Адаптер Cloudflare GraphQL Analytics (RUM). Токен живёт только здесь, на сервере."""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, TypeVar

import httpx

from dashboard.console.sites_contracts import Count, Vitals

ENDPOINT = "https://api.cloudflare.com/client/v4/graphql"
TIMEOUT_S = 20
TOP = 10
UNAVAILABLE = "Cloudflare недоступен"
REFUSED = "Cloudflare отклонил запрос"
_log = logging.getLogger(__name__)
T = TypeVar("T")
HOSTS_LIMIT = 50
_BREAKDOWNS = {"pages": "requestPath", "referrers": "refererHost", "countries": "countryName"}
_VITALS = {
    "lcp_ms": "largestContentfulPaintP75", "inp_ms": "interactionToNextPaintP75",
    "cls": "cumulativeLayoutShiftP75", "fcp_ms": "firstContentfulPaintP75",
    "ttfb_ms": "timeToFirstByteP75",
}


class AnalyticsError(RuntimeError):
    """Cloudflare не ответил или отверг запрос."""


def _filter(since: datetime, until: datetime, host: str | None) -> str:
    parts = [f'datetime_geq: "{since:%Y-%m-%dT%H:%M:%SZ}"',
             f'datetime_leq: "{until:%Y-%m-%dT%H:%M:%SZ}"', "bot: 0"]
    if host is not None:
        parts.append(f"requestHost: {json.dumps(host)}")
    return "{" + ", ".join(parts) + "}"


def _groups(alias: str, where: str, *, limit: int, dimension: str | None) -> str:
    dims = f"dimensions {{ {dimension} }}" if dimension else ""
    return (f"{alias}: rumPageloadEventsAdaptiveGroups(limit: {limit}, orderBy: [count_DESC], "
            f"filter: {where}) {{ count sum {{ visits }} {dims} }}")


def traffic_query(account: str, since: datetime, until: datetime, host: str) -> str:
    mine = _filter(since, until, host)
    blocks = [_groups("hosts", _filter(since, until, None), limit=HOSTS_LIMIT,
                      dimension="requestHost"),
              _groups("totals", mine, limit=1, dimension=None)]
    blocks += [_groups(alias, mine, limit=TOP, dimension=dim) for alias, dim in _BREAKDOWNS.items()]
    return (f"{{ viewer {{ accounts(filter: {{accountTag: {json.dumps(account)}}}) "
            f"{{ {' '.join(blocks)} }} }} }}")


def vitals_query(account: str, since: datetime, until: datetime, host: str) -> str:
    return (f"{{ viewer {{ accounts(filter: {{accountTag: {json.dumps(account)}}}) "
            f"{{ vitals: rumWebVitalsEventsAdaptiveGroups(limit: 1, "
            f"filter: {_filter(since, until, host)}) "
            f"{{ quantiles {{ {' '.join(_VITALS.values())} }} }} }} }} }}")


def counts(groups: list[dict[str, Any]], dimension: str) -> list[Count]:
    return [Count(name=g["dimensions"][dimension] or "—", views=g["count"],
                  visits=g["sum"]["visits"]) for g in groups]


def parse_traffic(account: dict[str, Any]) -> dict[str, Any]:
    total = account["totals"][0] if account["totals"] else None
    return {"hosts": [c.name for c in counts(account["hosts"], "requestHost")],
            "views": total["count"] if total else 0,
            "visits": total["sum"]["visits"] if total else 0,
            **{alias: counts(account[alias], dim) for alias, dim in _BREAKDOWNS.items()}}


def parse_vitals(account: dict[str, Any]) -> Vitals | None:
    if not account["vitals"]:
        return None
    raw = account["vitals"][0]["quantiles"]
    values: dict[str, float | None] = {}
    for field, source in _VITALS.items():
        value = raw.get(source)
        # API отдаёт времена в микросекундах; CLS — безразмерный счёт
        values[field] = None if value is None else (value if field == "cls" else value / 1000)
    return Vitals(**values)


class CloudflareRum:
    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._token = token
        self._transport = transport

    async def account(self, query: str) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport) as client:
                response = await client.post(
                    ENDPOINT, json={"query": query},
                    headers={"Authorization": f"Bearer {self._token}"})
            body = response.json()
        # текст провайдера может нести идентификаторы аккаунта: ни в ответ, ни в лог — только HTTP-код и категория
        except (httpx.HTTPError, ValueError) as error:
            _log.warning("cloudflare rum unavailable: %s", type(error).__name__)
            raise AnalyticsError(UNAVAILABLE) from error
        if not isinstance(body, dict) or body.get("errors"):
            _log.warning("cloudflare rum refused: HTTP %s, errors or odd shape", response.status_code)
            raise AnalyticsError(REFUSED)
        accounts = _dig(body, "data", "viewer", "accounts")
        if response.status_code != 200 or not isinstance(accounts, list) or not accounts \
                or not isinstance(accounts[0], dict):
            _log.warning("cloudflare rum empty answer: HTTP %s", response.status_code)
            raise AnalyticsError(REFUSED)
        return accounts[0]


def parsed(parse: Callable[[dict[str, Any]], T], account: dict[str, Any]) -> T:
    """Разбор ответа; неожиданная форма полей — тот же нормализованный отказ, не 500."""
    try:
        return parse(account)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as error:
        _log.warning("cloudflare rum odd answer shape: %s", type(error).__name__)
        raise AnalyticsError(REFUSED) from error


def _dig(body: dict[str, Any], *keys: str) -> Any:
    """Вложенное поле или None, если по пути попался не объект: ответ провайдера — не контракт."""
    node: Any = body
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node
