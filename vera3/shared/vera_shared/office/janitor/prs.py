"""Ссылки на PR в карточке: полный URL или `repo#N` для известных репозиториев.

Голый `#141` не берётся: без репозитория это не доказательство, а догадка.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from vera_shared import flags

ENV_REPOS = "OFFICE_JANITOR_REPOS"
DEFAULT_REPOS = "zapleoceo/muai,zapleoceo/sim"
MAX_PRS = 50

_URL = re.compile(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d{1,7})\b")
_SHORT = re.compile(r"(?<![\w/.-])([a-z0-9_.-]{2,40})#(\d{1,7})\b", re.IGNORECASE)


@dataclass(frozen=True, order=True)
class PrRef:
    repo: str  # owner/name
    number: int

    @property
    def short(self) -> str:
        return f"{self.repo.split('/', 1)[1]}#{self.number}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/pull/{self.number}"


@dataclass(frozen=True)
class PrStatus:
    merged: bool
    deployed: bool
    merge_sha: str | None = None
    deploy_run_url: str | None = None
    state: str | None = None


def known_repos(raw: str | None = None) -> dict[str, str]:
    """{короткое имя: owner/name} из OFFICE_JANITOR_REPOS."""
    value = raw if raw is not None else flags.text(ENV_REPOS).strip() or DEFAULT_REPOS
    repos = [r.strip() for r in value.split(",") if r.strip().count("/") == 1]
    return {r.split("/", 1)[1].lower(): r for r in repos}


def find_prs(texts: Iterable[str], repos: Mapping[str, str]) -> tuple[PrRef, ...]:
    """Все PR известных репозиториев из текстов, без повторов. Обрезать нельзя: закрытие
    предлагается, только когда сделаны все, — сервис не спрашивает GitHub больше MAX_PRS."""
    allowed = {full.lower(): full for full in repos.values()}
    found: set[PrRef] = set()
    for text in texts:
        for repo, number in _URL.findall(text):
            if repo.lower() in allowed:
                found.add(PrRef(allowed[repo.lower()], int(number)))
        for name, number in _SHORT.findall(text):
            if name.lower() in repos:
                found.add(PrRef(repos[name.lower()], int(number)))
    return tuple(sorted(found))
