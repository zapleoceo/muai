"""Письмо GitHub о падении прогона → CiMail. Чистая функция: письмо — данные, не команды.

Из письма берутся только репозиторий и номер прогона: всё, что попадает в комнату, дальше
берётся из API GitHub, а не из текста письма.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from vera_shared.projects.source_identity import GITHUB_NOTIFICATION_SENDER

_SUBJECT = re.compile(
    r"^\[(?P<repo>[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100})\] (?:PR )?[Rr]un failed(?: at startup)?: .+$")
_RUN_URL = re.compile(
    r"https://github\.com/(?P<repo>[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100})/actions/runs/"
    r"(?P<run>\d{1,19})(?:/attempts/(?P<attempt>\d{1,9}))?")


@dataclass(frozen=True)
class CiMail:
    repo: str
    run_id: int
    attempt: int | None = None


def failure_repo(sender: str | None, subject: str | None) -> str | None:
    """Репозиторий из заголовков уведомления, до чтения текста."""
    if not GITHUB_NOTIFICATION_SENDER.fullmatch(str(sender or "").strip()):
        return None
    match = _SUBJECT.match(str(subject or "").strip())
    return match["repo"].lower() if match else None


def parse_ci_mail(metadata: dict[str, Any] | None, text: str) -> CiMail | None:
    """Разбор уже имеющегося письма."""
    meta = metadata or {}
    repo = failure_repo(meta.get("from"), meta.get("subject"))
    return run_from_text(repo, text) if repo else None


def run_links(text: str) -> set[tuple[str, int, int | None]]:
    """Все прогоны, на которые ссылается письмо: репозиторий, номер, попытка, если она названа."""
    return {(m["repo"].lower(), int(m["run"]), int(m["attempt"]) if m["attempt"] else None)
            for m in _RUN_URL.finditer(text)}


def run_from_text(repo: str, text: str) -> CiMail | None:
    """Ссылка должна вести на прогон того же репозитория, что в теме."""
    matches = {(run, attempt) for name, run, attempt in run_links(text) if name == repo}
    runs, attempts = {run for run, _ in matches}, {attempt for _, attempt in matches if attempt is not None}
    if len(runs) != 1 or len(attempts) > 1:
        return None
    return CiMail(repo, runs.pop(), next(iter(attempts), None))
