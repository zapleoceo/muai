"""Журнал запросов uvicorn без данных входа."""
from __future__ import annotations

import logging
import re

# Вход дашборда и пульта: параметры не пишутся никогда.
_LOGIN = re.compile(r"/(?:login|api/tg_login|dashboard-sso|console-sso"
                    r"|console/(?:login|dashboard-login|auth/[^?]*))/?\?")
# Остальные пути: ответы OAuth с одноразовым кодом.
_ONE_TIME = re.compile(r"[?&](?:code|state)=")


class HideLoginCodes(logging.Filter):
    """uvicorn пишет путь вместе с параметрами: у входа и ответов OAuth они отрезаются."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5:
            path = str(args[2])
            if _LOGIN.match(path) or _ONE_TIME.search(path):
                record.args = (*args[:2], path.split("?", 1)[0], *args[3:])
        return True


def hide_login_codes() -> None:
    """uvicorn настраивает журнал до импорта приложения, поэтому фильтр остаётся."""
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, HideLoginCodes) for item in logger.filters):
        logger.addFilter(HideLoginCodes())
