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
EXACT_GRANT_UPSTREAMS = frozenset({"sniffer/owner"})
# Коннекторы, где чтение и запись выдаются отдельно, и их инструменты чтения. Любой другой их
# инструмент, и будущий тоже, требует записи `проект/апстрим:write` у самого агента.
WRITE = ":write"
WRITE_GRANT_UPSTREAMS: dict[str, frozenset[str]] = {"aib/broker": frozenset({"catalog", "read"})}


def normalize_allow(entries: Iterable[str]) -> list[str]:
    """Права агента: `*` (все коннекторы, и будущие тоже), `проект`, `проект/апстрим` или
    `проект/апстрим:write` для коннекторов из `WRITE_GRANT_UPSTREAMS`."""
    out: set[str] = set()
    for raw in entries:
        entry = (raw or "").strip().lower()
        if not entry:
            continue
        if entry == ALL:
            out.add(ALL)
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
    grants = set(allow)
    scope = f"{project}/{upstream}"
    if scope in EXACT_GRANT_UPSTREAMS:
        return scope in grants
    return bool(grants & {ALL, project, scope, scope + WRITE})


def split_connector(connector: str) -> tuple[str, str]:
    project, _, slug = connector.partition("/")
    return project, slug


def access_level(allow: Iterable[str], connector: str) -> Level:
    """«write» бывает только там, где запись выдаётся отдельно от чтения."""
    grants = set(allow)
    if connector in WRITE_GRANT_UPSTREAMS and connector + WRITE in grants:
        return "write"
    return "read" if allowed(grants, *split_connector(connector)) else "none"


def needs_write(project: str, upstream: str, tool: str) -> bool:
    """Инструмент меняет или запускает и требует отдельной записи прав, а не общей."""
    reading = WRITE_GRANT_UPSTREAMS.get(f"{project}/{upstream}")
    return reading is not None and tool not in reading


def tool_allowed(allow: Iterable[str], project: str, upstream: str, tool: str) -> bool:
    """Право на инструмент. `*`, `проект` и `проект/апстрим` не дают записи там, где она отдельная."""
    grants = set(allow)
    if needs_write(project, upstream, tool):
        return f"{project}/{upstream}{WRITE}" in grants
    return allowed(grants, project, upstream)
