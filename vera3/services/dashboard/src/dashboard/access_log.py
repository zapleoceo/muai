"""Журнал запросов uvicorn без одноразовых кодов входа."""
from __future__ import annotations

import logging
import re

_ONE_TIME = re.compile(r"[?&](?:code|state)=")


class HideLoginCodes(logging.Filter):
    """uvicorn пишет путь вместе с параметрами: у ответов OAuth и входа по коду они отрезаются."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and _ONE_TIME.search(str(args[2])):
            record.args = (*args[:2], str(args[2]).split("?", 1)[0], *args[3:])
        return True


def hide_login_codes() -> None:
    """uvicorn настраивает журнал до импорта приложения, поэтому фильтр остаётся."""
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, HideLoginCodes) for item in logger.filters):
        logger.addFilter(HideLoginCodes())
