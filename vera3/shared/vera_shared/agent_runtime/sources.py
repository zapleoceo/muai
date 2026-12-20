"""Подсказки источников (H2, T1 §18.3 п.3): цель вызова, отчёт прогона, helps_with.

Флаг `HUB_SOURCE_STATS` (по умолчанию выключен): без него ничего не пишется и не
читается. Таблицы — миграция 104; пока её нет, ошибка чтения или записи даёт
пустую подсказку и предупреждение в лог, а не отказ агенту.
Всё, что приходит от агента, проходит через белый список и предел длины.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from vera_shared.hub.names import PROJECTS, valid_slug
from vera_shared.hub.repo_sources import helps_with, record_source_call, report_useful

log = logging.getLogger(__name__)

MAX_PURPOSE = 64
MAX_ITEMS = 20
_RUN_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_ON = ("1", "on", "true", "yes")


def source_stats_on() -> bool:
    return os.environ.get("HUB_SOURCE_STATS", "off").strip().lower() in _ON


def clean_purpose(value: Any) -> str:
    """Цель — короткая строка для группировки: одна строка, без управляющих символов, ≤64."""
    if not isinstance(value, str):
        return ""
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    return text.lower()[:MAX_PURPOSE].strip()


def valid_connector(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    project, _, slug = value.partition("/")
    return project in PROJECTS and valid_slug(slug)


def _items(items: Any) -> list[tuple[str, str, bool]]:
    out: list[tuple[str, str, bool]] = []
    for item in items[:MAX_ITEMS] if isinstance(items, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("useful"), bool):
            continue
        purpose = clean_purpose(item.get("purpose"))
        if valid_connector(item.get("connector")) and purpose:
            out.append((item["connector"], purpose, item["useful"]))
    return out


async def report_sources(agent: str, run_id: str, items: Any) -> int:
    """Итог прогона: какие источники пригодились. Повтор того же run_id ничего не меняет."""
    if not source_stats_on() or not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        return 0
    clean = _items(items)
    if not clean:
        return 0
    try:
        return await report_useful(agent, run_id, clean)
    except SQLAlchemyError as exc:
        log.warning("agent_runtime: source report not saved: %s", type(exc).__name__)
        return 0


async def note_call(agent: str, connector: str, purpose: str, ms: int) -> None:
    if not source_stats_on() or not purpose or not valid_connector(connector):
        return
    try:
        await record_source_call(agent, connector, clean_purpose(purpose), max(0, ms))
    except SQLAlchemyError as exc:
        log.warning("agent_runtime: source call not counted: %s", type(exc).__name__)


async def helps_for(agent: str) -> dict[str, list[str]]:
    """Подсказки агента для каталога; без флага или без таблицы — пусто."""
    if not source_stats_on():
        return {}
    try:
        return await helps_with(agent)
    except SQLAlchemyError as exc:
        log.warning("agent_runtime: helps_with unavailable: %s", type(exc).__name__)
        return {}
