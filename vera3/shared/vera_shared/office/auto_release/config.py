"""Где выпуск идёт сам: переключатель и устройство CI каждого репозитория."""
from __future__ import annotations

import logging
import re

from vera_shared import flags
from vera_shared.office.deploy_runs import GITHUB_OWNER, RULES
from vera_shared.office.deploy_runs import Rule as Rule

log = logging.getLogger(__name__)

ENV = "OFFICE_AUTO_RELEASE"
_PULL = re.compile(rf"https://github\.com/{GITHUB_OWNER}/([\w.-]+)/pull/([1-9]\d*)/?")
Pull = tuple[str, int]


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
