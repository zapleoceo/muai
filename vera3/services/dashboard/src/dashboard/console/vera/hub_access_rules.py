"""Права клиента хаба по одному коннектору: чистые функции над записью `hub_agents.allow`."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from vera_shared.hub.names import (
    ALL,
    EXACT_GRANT_UPSTREAMS,
    WRITE,
    WRITE_GRANT_UPSTREAMS,
    allowed,
)

from dashboard.console.vera.hub_catalog import visible_in_personal_hub

Level = Literal["none", "read", "write"]
Via = Literal["", "all", "project", "exact"]


def split_connector(connector: str) -> tuple[str, str]:
    project, _, slug = connector.partition("/")
    return project, slug


def access_level(allow: Iterable[str], connector: str) -> Level:
    """«write» бывает только там, где запись выдаётся отдельно от чтения."""
    grants = set(allow)
    if connector in WRITE_GRANT_UPSTREAMS and connector + WRITE in grants:
        return "write"
    return "read" if allowed(grants, *split_connector(connector)) else "none"


def access_via(allow: Iterable[str], connector: str) -> Via:
    """Откуда право: общее (`*`), на проект целиком или на сам коннектор."""
    grants = set(allow)
    project, slug = split_connector(connector)
    if not allowed(grants, project, slug):
        return ""
    if connector in EXACT_GRANT_UPSTREAMS:
        return "exact"
    if ALL in grants:
        return "all"
    return "project" if project in grants else "exact"


def _revoke(grants: set[str], connector: str, inventory: Iterable[str]) -> set[str]:
    """Общую запись, которая даёт этот коннектор, заменяет список остальных нынешних."""
    target = split_connector(connector)
    broad = {entry for entry in (ALL, target[0]) if entry in grants and allowed({entry}, *target)}
    left = grants - broad - {connector, connector + WRITE}
    return left | {key for key in inventory if key != connector and allowed(broad, *split_connector(key))}


def change_access(allow: Iterable[str], connector: str, level: Level, inventory: Iterable[str]) -> list[str]:
    """Новый список прав. `inventory` — все строки хаба, включая выключенные и скрытые с экрана:
    иначе отзыв одного коннектора забрал бы у клиента и другие. Чужие записи не нормализуются."""
    grants = set(allow)
    if level == "none":
        return sorted(_revoke(grants, connector, inventory))
    if level == "write":
        return sorted(grants | {connector + WRITE})
    grants.discard(connector + WRITE)
    if not allowed(grants, *split_connector(connector)):
        grants.add(connector)
    return sorted(grants)


def grant_all(allow: Iterable[str], inventory: Iterable[str]) -> list[str]:
    """Все нынешние видимые коннекторы на чтение. Особые (только поимённо) владелец включает сам."""
    grants = set(allow)
    grants |= {key for key in inventory
               if key not in EXACT_GRANT_UPSTREAMS and visible_in_personal_hub(*split_connector(key))
               and not allowed(grants, *split_connector(key))}
    return sorted(grants)
