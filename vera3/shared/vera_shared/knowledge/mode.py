"""Выключатели слоя знаний: очередь `KNOWLEDGE_QUEUE` и разбор фактов `KNOWLEDGE_FACTS`. Незнакомое значение — off."""
from __future__ import annotations

import os
from datetime import UTC, datetime
from enum import StrEnum


class QueueMode(StrEnum):
    OFF = "off"
    SHADOW = "shadow"


def queue_mode() -> QueueMode:
    raw = os.environ.get("KNOWLEDGE_QUEUE", "").strip().lower()
    return QueueMode.SHADOW if raw == QueueMode.SHADOW else QueueMode.OFF


class FactsMode(StrEnum):
    """Разбор фактов: выключен, только правила или правила и модель."""
    OFF = "off"
    RULES = "rules"
    MODEL = "model"


def facts_since() -> datetime | None:
    """`KNOWLEDGE_FACTS_SINCE`: события, принятые раньше, не разбираются. Нет даты или она непонятна — None."""
    try:
        found = datetime.fromisoformat(os.environ.get("KNOWLEDGE_FACTS_SINCE", "").strip())
    except ValueError:
        return None
    return found.astimezone(UTC).replace(tzinfo=None) if found.tzinfo else found


def facts_mode() -> FactsMode:
    """Off, пока нет всех трёх условий: названного режима, даты начала и работающей очереди.

    Дата обязательна, чтобы включение само не запустило разбор всего архива."""
    raw = os.environ.get("KNOWLEDGE_FACTS", "").strip().lower()
    if raw not in (FactsMode.RULES, FactsMode.MODEL) or facts_since() is None or queue_mode() is QueueMode.OFF:
        return FactsMode.OFF
    return FactsMode(raw)
