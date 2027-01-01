"""Имена хаба: проекты, слаги, префиксы инструментов и права агентов.

Инструмент апстрима отдаётся агенту как `<проект>__<апстрим>__<инструмент>`.
Слаги — только `[a-z0-9]`, без `_`, поэтому разбор по первым двум `__`
однозначен, а пара (проект, апстрим) уникальна в БД — коллизий нет.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Literal

PROJECTS: dict[str, str] = {
    "vera": "Vera",
    "aib": "AIbroker",
    "sniffer": "SnifferBot",
    "sim": "SIM",
    "stepan": "Stepan2",
    "itstep": "IT STEP",
    "personal": "Personal",
}
SEP = "__"
# MCP ограничивает имя инструмента 128 символами
MAX_TOOL_NAME = 128
_SLUG = re.compile(r"[a-z][a-z0-9]{1,15}")
_AGENT = re.compile(r"[a-z][a-z0-9_-]{1,31}")


class HubNameError(ValueError):
    """Недопустимый слаг, имя агента или запись прав."""


def valid_slug(value: str) -> bool:
    return bool(_SLUG.fullmatch(value or ""))


def valid_category(value: str) -> bool:
    return valid_slug(value)


def valid_agent_name(value: str) -> bool:
    return bool(_AGENT.fullmatch(value or ""))


def tool_name(project: str, upstream: str, tool: str) -> str:
    return f"{project}{SEP}{upstream}{SEP}{tool}"


def split_tool_name(name: str) -> tuple[str, str, str] | None:
    """(проект, апстрим, инструмент) или None, если имя не из хаба."""
    parts = (name or "").split(SEP, 2)
    if len(parts) != 3 or not all(parts):
        return None
    project, upstream, tool = parts
    if project not in PROJECTS or not valid_slug(upstream):
        return None
    return project, upstream, tool


Level = Literal["none", "read", "write"]
ALL = "*"
SEARCH_CONSOLE = "personal/searchconsole"
ANALYTICS = "personal/analytics"
EXACT_GRANT_UPSTREAMS = frozenset({"sniffer/owner", "vera/instagram", SEARCH_CONSOLE, ANALYTICS})
# Коннекторы, где чтение и запись выдаются отдельно, и их инструменты чтения. Любой другой их
# инструмент, и будущий тоже, требует записи `проект/апстрим:write` у самого агента.
WRITE = ":write"
VERANDA = "personal/veranda"
_VERANDA_WRITERS = frozenset({"dot", "claude-duet"})
WRITE_GRANT_UPSTREAMS: dict[str, frozenset[str]] = {
    "vera/instagram": frozenset({"status", "posts", "comments", "dialogs", "messages"}),
    "aib/broker": frozenset({"catalog", "read"}),
    # Veranda PHP tool registry at 8410cad2. New tools require explicit classification.
    VERANDA: frozenset({
        "banya_checks", "banya_day_report", "banya_month_report", "banya_table_report", "banya_tables_list",
        "bloggers_report", "cashflow_day_checks", "cashflow_day_column", "cashflow_day_revenue", "cashflow_month",
        "employees_worked_hours", "kitchen_now", "kitchen_receipts",
        "menu_admin_categories", "menu_admin_ingredient_categories", "menu_admin_ingredient_category",
        "menu_admin_items", "menu_admin_prepacks", "menu_admin_product", "menu_admin_workshops",
        "order_guest_lookup", "order_locations", "order_menu", "order_open_checks", "order_pickup_status",
        "order_staff_status",
        "payday_balances", "payday_cash_shift", "payday_cash_shift_transaction", "payday_cash_shifts",
        "payday_checks", "payday_day", "payday_employees", "payday_expenses", "payday_finance_lookup",
        "payday_finance_transaction", "payday_finance_transactions", "payday_ingredient", "payday_pack",
        "payday_payment_method", "payday_payment_methods", "payday_storage", "payday_supplies", "payday_supply",
        "payday_supply_catalog", "payday_supply_items", "payday_transfers",
        "reservation_get", "reservation_halls", "reservation_tables", "reservations_list",
        "roma_product_sales", "schedule_current", "schedule_staff", "schedule_versions",
        "stoplist_active", "stoplist_history", "zapara_day", "zapara_range",
    }),
}


#: Общие роли: запись `@роль` в правах агента равна её списку, и правка списка меняет доступ сразу всем.
#: Роль не содержит памяти с письмами, Instagram, Threads, личного Telegram и записи в Брокере.
ROLES: dict[str, tuple[str, ...]] = {
    "@developer": ("vera/server", "vera/github", "vera/wiki", "vera/room", "aib/broker", "sniffer/catalog"),
}


def expand(allow: Iterable[str]) -> set[str]:
    """Права с раскрытыми ролями."""
    return {grant for entry in allow for grant in ROLES.get(entry, (entry,))}


def normalize_allow(entries: Iterable[str]) -> list[str]:
    """Права агента: `*` (все коннекторы, и будущие тоже), `@роль` из `ROLES`, `проект`, `проект/апстрим`
    или `проект/апстрим:write` для коннекторов из `WRITE_GRANT_UPSTREAMS`."""
    out: set[str] = set()
    for raw in entries:
        entry = (raw or "").strip().lower()
        if not entry:
            continue
        if entry == ALL or entry in ROLES:
            out.add(entry)
            continue
        if entry.endswith(WRITE) and entry.removesuffix(WRITE) in WRITE_GRANT_UPSTREAMS:
            out.add(entry)
            continue
        project, _, upstream = entry.partition("/")
        if project not in PROJECTS or (upstream and not valid_slug(upstream)):
            raise HubNameError(f"invalid grant {entry!r}: use project or project/upstream")
        out.add(entry)
    if ALL in out:
        return [ALL, *sorted(g for g in out if g in EXACT_GRANT_UPSTREAMS or g.endswith(WRITE))]
    return sorted(out)


def allowed(allow: Iterable[str], project: str, upstream: str) -> bool:
    grants = expand(allow)
    scope = f"{project}/{upstream}"
    if scope in EXACT_GRANT_UPSTREAMS:
        return scope in grants or (scope in WRITE_GRANT_UPSTREAMS and scope + WRITE in grants)
    return bool(grants & {ALL, project, scope} or scope != VERANDA and scope + WRITE in grants)


def split_connector(connector: str) -> tuple[str, str]:
    project, _, slug = connector.partition("/")
    return project, slug


def _write_allowed(grants: set[str], connector: str, actor: str | None) -> bool:
    if connector + WRITE not in grants:
        return False
    if connector != VERANDA:
        return True
    return actor in _VERANDA_WRITERS and allowed(grants, *split_connector(connector))


def access_level(allow: Iterable[str], connector: str, *, actor: str | None = None) -> Level:
    """«write» бывает только там, где запись выдаётся отдельно от чтения."""
    grants = expand(allow)
    if connector in WRITE_GRANT_UPSTREAMS and _write_allowed(grants, connector, actor):
        return "write"
    return "read" if allowed(grants, *split_connector(connector)) else "none"


def needs_write(project: str, upstream: str, tool: str) -> bool:
    """Инструмент меняет или запускает и требует отдельной записи прав, а не общей."""
    reading = WRITE_GRANT_UPSTREAMS.get(f"{project}/{upstream}")
    return reading is not None and tool not in reading


def tool_allowed(allow: Iterable[str], project: str, upstream: str, tool: str, *, actor: str | None = None) -> bool:
    """Право на инструмент. `*`, `проект` и `проект/апстрим` не дают записи там, где она отдельная."""
    grants = expand(allow)
    if needs_write(project, upstream, tool):
        return _write_allowed(grants, f"{project}/{upstream}", actor)
    return allowed(grants, project, upstream)
