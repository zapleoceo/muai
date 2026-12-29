"""Где выпуск идёт сам: переключатель и устройство CI каждого репозитория."""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from vera_shared import flags

log = logging.getLogger(__name__)

ENV = "OFFICE_AUTO_RELEASE"
GITHUB_OWNER = "zapleoceo"
#: начало названия шага, которым выкладка сообщает: остановилась не из-за правки. Дальше идёт причина
OUTSIDE = "Правка ни при чём"
_PULL = re.compile(rf"https://github\.com/{GITHUB_OWNER}/([\w.-]+)/pull/([1-9]\d*)/?")
Pull = tuple[str, int]


@dataclass(frozen=True)
class Rule:
    """ci и deploy: файлы workflow проверки PR и выкладки. None: в проекте такого нет, ждать нечего.
    full: начало имени задания с тестами, которого нет в прогоне черновика. Прогон без него слияния не разрешает.
    None: достаточно любого успешного прогона PR.
    after: имя (run-name) полного прогона основной ветки после слияния. None: такого прогона ещё нет.
    paths: файлы, правка которых запускает выкладку, как `paths` в workflow. None: любые.
    ci_paths: CI этого репозитория запускают те же файлы."""
    repo: str
    branch: str
    ci: str | None = None
    deploy: str | None = None
    full: str | None = None
    after: str | None = None
    paths: str | None = None
    ci_paths: bool = False

    def skips_deploy(self, files: Iterable[str]) -> bool:
        """Ни один файл выкладку не запускает, ждать её нечего."""
        return self.paths is not None and not any(re.fullmatch(self.paths, name) for name in files)


RULES = {rule.repo: rule for rule in (
    Rule("muai", "master", "deploy", "deploy", after="Full tests of master",
         paths=r"vera3/(?!docs/.*\.md$).+|\.github/workflows/deploy\.yml", ci_paths=True),
    Rule("AIbroker", "master", "deploy", "deploy", "affected", after="Full tests of master"),
    Rule("sniffer", "master", "quality", "deploy", "ruff · mypy · pytest"),
    Rule("veranda_my", "main", "ci", "deploy", "MCP на MariaDB"),
    Rule("sim", "main", "ci", "ci"),
    Rule("academy", "main", "ci"),
    Rule("zapleo.com", "main", "deploy", "deploy", paths=r"(?!.*\.md$|docs/|\.archive/).+"),
    Rule("Webworms", "main"),
)}


def _entries(raw: str | None = None) -> frozenset[tuple[str, int | None]]:
    """`muai,AIbroker#320`: весь репозиторий или один PR. Неизвестная запись ничего не включает."""
    found = set()
    for part in filter(None, (p.strip() for p in (raw if raw is not None else flags.text(ENV)).split(","))):
        repo, mark, number = part.partition("#")
        if repo not in RULES or mark and not (number.isascii() and number.isdecimal() and int(number)):
            log.error("%s: unknown entry %r", ENV, part)
            continue
        found.add((repo, int(number) if mark else None))
    return frozenset(found)


def switched_on() -> bool:
    return bool(_entries())


def rule_for(repo: str | None, pr: int | None) -> Rule | None:
    """None: этот PR выпускают прежним порядком."""
    on = _entries()
    return RULES[repo] if repo and ((repo, None) in on or (repo, pr) in on) else None


def known(url: object) -> Pull | None:
    """PR из ссылки, если для его репозитория есть правило, включено оно или нет."""
    found = _PULL.fullmatch(str(url or "").strip())
    return (found[1], int(found[2])) if found and found[1] in RULES else None


def pull_of(url: object) -> Pull | None:
    """PR из ссылки, если его выпускает сервер."""
    pull = known(url)
    return pull if pull and rule_for(*pull) else None


def outside_reason(jobs: Iterable[dict[str, Any]]) -> str | None:
    """Причина остановки выкладки, в которой правка не виновата. None: выкладка её не назвала."""
    names = (str(step.get("name")) for job in jobs for step in job.get("steps") or ()
             if step.get("conclusion") == "success")
    return next((name.removeprefix(OUTSIDE).lstrip(": ") for name in names if name.startswith(OUTSIDE)), None)
