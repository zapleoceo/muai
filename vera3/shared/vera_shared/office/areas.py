"""Работа (IT STEP) или личное: по проекту, ссылкам и путям задачи."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal

from sqlalchemy import Row

from vera_shared import flags
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.jira_only import JIRA_ONLY_PROJECTS

Area = Literal["work", "personal"]
WORK: Area = "work"
PERSONAL: Area = "personal"

# Рабочее — IT STEP и его продукты; всё остальное (GitHub zapleoceo) — личное. Это только
# фильтр отображения в пульте: не права и не граница сводок.
# Stepan — продукт IT STEP Jakarta (domain-model.md); SIN/STEP и «ИИ-звонилка» —
# те же рабочие проекты, что office-hourly прячет из часового отчёта.
# SINOS — метка из карточек комнаты (SINOS-…), SintOS — имя репозитория
WORK_PROJECTS = ("IT STEP", "SintOS", "SINOS", "Sintegrum", "Sinregrum", "SinHRM", "Lamas",
                 "Stepan", "Stepan2", "SIN", "STEP", "ИИ-звонилка")
WORK_HOSTS = ("gitlab", "itstep.org", "itstep.atlassian.net")
WORK_TASK_PREFIXES = ("SIN-", "SINOS-", "STEP-")
WORK_PROJECTS_ENV = "CONSOLE_WORK_PROJECTS"
WORK_HOSTS_ENV = "CONSOLE_WORK_HOSTS"

_HOST = re.compile(r"(?:[a-z][a-z0-9+.-]*://|git@)(?:[^/\s@]+@)?([a-z0-9.-]+)", re.IGNORECASE)
_SEGMENT = re.compile(r"[/\\]+")
_MIN_FOLDER_KEY = 5


def _key(name: str) -> str:
    return re.sub(r"[\s_\-.]+", "", name.casefold())


def _listed(raw: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if not raw.strip():
        return default
    return tuple(part.strip() for part in raw.split(",") if part.strip())


@dataclass(frozen=True)
class AreaRules:
    projects: frozenset[str]
    hosts: tuple[str, ...]

    def is_work_project(self, name: str | None) -> bool:
        return name is not None and _key(name) in self.projects

    def is_work_folder(self, name: str) -> bool:
        # короткие SIN/STEP — имена проектов, но как папка («src/step») встречаются где угодно
        key = _key(name)
        return len(key) >= _MIN_FOLDER_KEY and key in self.projects

    def is_work_host(self, host: str) -> bool:
        """Домен (`itstep.org`) — он сам или его поддомен; метка (`gitlab`) — первая часть имени.

        `itstep.org.example` и `mygitlab.io` своими не считаются.
        """
        host = host.casefold().rstrip(".")
        for mark in self.hosts:
            if "." in mark:
                if host == mark or host.endswith(f".{mark}"):
                    return True
            elif host == mark or host.startswith(f"{mark}."):
                return True
        return False


def load_rules() -> AreaRules:
    """Списки читаются при каждом запросе: смена env не требует перезапуска кода."""
    return _rules(flags.text(WORK_PROJECTS_ENV), flags.text(WORK_HOSTS_ENV))


@lru_cache(maxsize=8)  # экран спрашивает правила на каждую строку, а меняются они только вместе с env
def _rules(raw_projects: str, raw_hosts: str) -> AreaRules:
    projects, hosts = _listed(raw_projects, WORK_PROJECTS), _listed(raw_hosts, WORK_HOSTS)
    return AreaRules(frozenset(_key(p) for p in projects), tuple(h.casefold() for h in hosts))


def _texts(values: Iterable[Any]) -> list[str]:
    out: list[str] = []
    for value in values or ():
        if isinstance(value, str):
            out.append(value)
        elif isinstance(value, dict) and isinstance(value.get("ref"), str):
            out.append(value["ref"])
    return out


def _mentions_work_host(text: str, rules: AreaRules) -> bool:
    # Рабочее имя — часть адреса, а адрес — часть текста: без подстроки разбирать нечего.
    low = text.casefold()
    if not any(mark in low for mark in rules.hosts):
        return False
    if any(rules.is_work_host(m.group(1)) for m in _HOST.finditer(text)):
        return True
    return any(rules.is_work_host(part) for part in _SEGMENT.split(text) if part)


def _path_in_work_repo(path: str, rules: AreaRules) -> bool:
    return any(rules.is_work_folder(part) for part in _SEGMENT.split(path) if part)


def names_work(text: str, rules: AreaRules) -> bool:
    """Рабочее имя или адрес в свободном тексте, например в заголовке окна: те же списки, что у карточек.

    SIN и STEP — только с номером задачи: сами по себе это обычные слова."""
    low = text.casefold()
    words = re.split(r"[\W_]+", low)
    names = {*words, *(first + second for first, second in zip(words, words[1:], strict=False))}
    prefixes = "|".join(re.escape(prefix.casefold()) for prefix in WORK_TASK_PREFIXES)
    return (any(rules.is_work_folder(name) for name in names) or bool(names & {_key(p) for p in JIRA_ONLY_PROJECTS})
            or any(rules.is_work_host(host) for host in re.findall(r"[a-z0-9][a-z0-9.-]*", low))
            or re.search(rf"(?<!\w)(?:{prefixes})\d", low) is not None)


def area_of(row: RoomTaskRow | Row, rules: AreaRules) -> Area:
    if row.task_id.upper().startswith(WORK_TASK_PREFIXES) or rules.is_work_project(row.project):
        return WORK
    refs, paths = _texts(row.refs), _texts(row.paths)
    if any(_mentions_work_host(t, rules) for t in (*refs, *paths)):
        return WORK
    return WORK if any(_path_in_work_repo(p, rules) for p in paths) else PERSONAL
