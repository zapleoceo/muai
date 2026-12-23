"""«Параметры развёртывания» в «Оповещениях и очереди»: только чтение, только эти имена.

Наружу уходят одни числа: всё, что на число не похоже, показывается как «не задано».
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from vera_shared.control import get_settings_values

from dashboard.console.vera.gate import section_router

log = logging.getLogger(__name__)
router = section_router()
_NUMBER = re.compile(r"[0-9]{1,9}(\.[0-9]{1,4})?")

# Окружение: compose передаёт пульту те же значения, что и самим сервисам.
ENV_PARAMS = (
    ("BRAIN_TRIAGE_REPLICAS", "Обработчиков входящих", ""),
    ("TRIAGE_CONCURRENCY", "Запросов к модели сразу у одного обработчика", ""),
    ("TRIAGE_BATCH_SIZE", "Событий за один заход", ""),
    ("TRIAGE_POLL_INTERVAL_S", "Пауза, когда очередь пуста", "с"),
    ("GMAIL_POLL_S", "Как часто проверяется почта Gmail", "с"),
    ("VERA_DAILY_GLOBAL_CAP_USD", "Расход на модели за день: предупредить", "$"),
)
# Таблица `app_control`: в пульте эти ключи не правятся (`studio.EDITABLE`).
CONTROL_PARAMS = (
    ("TRIAGE_BACKLOG_WARN", "Очередь разбора: предупредить", "событий"),
    ("TRIAGE_BACKLOG_HUGE", "Очередь разбора: поднять тревогу", "событий"),
    ("CLUSTER_LABEL_DEADLINE_S", "Ждать название группы на графе людей", "с"),
    ("CLUSTER_LABEL_RETRIES", "Повторов, если названия группы нет", ""),
    ("MEDIA_MIN_OWN_MESSAGES", "Ваших сообщений в группе, чтобы разбирать её фото", ""),
    ("GRAPH_HUB_PERCENTILE", "Граф людей: кого считать связанным со всеми", "перцентиль"),
)


def _item(name: str, title: str, unit: str, raw: str | None) -> dict[str, Any]:
    return {"name": name, "title": title, "unit": unit,
            "value": raw if raw and _NUMBER.fullmatch(raw) else None}


@router.get("/deploy-params")
async def vera_deploy_params() -> list[dict[str, Any]]:
    try:
        stored = await get_settings_values()
    except (SQLAlchemyError, OSError) as error:
        log.warning("deploy params: app_control unavailable: %s", type(error).__name__)
        stored = {}
    return ([_item(name, title, unit, os.environ.get(name)) for name, title, unit in ENV_PARAMS]
            + [_item(name, title, unit, stored.get(name.lower())) for name, title, unit in CONTROL_PARAMS])
