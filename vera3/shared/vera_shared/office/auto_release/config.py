"""Где выпуск идёт сам: переключатель и устройство CI каждого репозитория."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from vera_shared import flags

log = logging.getLogger(__name__)

ENV = "OFFICE_AUTO_RELEASE"
GITHUB_OWNER = "zapleoceo"


@dataclass(frozen=True)
class Rule:
    """ci и deploy: файлы workflow проверки PR и выкладки.

    trigger: чем запускается полный прогон на свежем слиянии с основной веткой, не меняя SHA.
    proof: чем прогон доказывает проверенное дерево. tree: квитанции checkout и полного прогона,
    checkout: квитанцию пишет только полный прогон, time: квитанций нет, выкладка проверяет код сама."""
    repo: str
    branch: str
    ci: str
    deploy: str
    trigger: Literal["ready", "reopen"] = "ready"
    proof: Literal["tree", "checkout", "time"] = "tree"


RULES = {rule.repo: rule for rule in (
    Rule("muai", "master", "deploy", "deploy"),
    Rule("AIbroker", "master", "deploy", "deploy"),
    Rule("sniffer", "master", "quality", "deploy", proof="checkout"),
    Rule("veranda_my", "main", "ci", "deploy"),
    Rule("sim", "main", "ci", "ci", trigger="reopen", proof="time"),
)}


def _entries(raw: str | None = None) -> frozenset[tuple[str, int | None]]:
    """`muai,sim#320`: весь репозиторий или один PR. Неизвестная запись ничего не включает."""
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
