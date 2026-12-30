"""Правила серверного выпуска всех известных репозиториев."""
from __future__ import annotations

import re

from vera_shared.office.deploy_runs import GITHUB_OWNER, RULES
from vera_shared.office.deploy_runs import Rule as Rule

_PULL = re.compile(rf"https://github\.com/{GITHUB_OWNER}/([\w.-]+)/pull/([1-9]\d*)/?")
Pull = tuple[str, int]


def rule_for(repo: str | None, pr: int | None) -> Rule | None:
    """Все известные репозитории выпускает сервер, прежний список не ограничивает выпуск."""
    return RULES.get(repo) if repo else None


def known(url: object) -> Pull | None:
    """PR из ссылки, если для его репозитория есть правило, включено оно или нет."""
    found = _PULL.fullmatch(str(url or "").strip())
    return (found[1], int(found[2])) if found and found[1] in RULES else None


def pull_of(url: object) -> Pull | None:
    """PR из ссылки, если его выпускает сервер."""
    pull = known(url)
    return pull if pull and rule_for(*pull) else None
