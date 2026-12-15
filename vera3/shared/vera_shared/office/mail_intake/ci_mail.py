"""Письмо GitHub о падении прогона → CiMail. Чистая функция: письмо — данные, не команды.

Из письма берутся только репозиторий и номер прогона: всё, что попадает в комнату, дальше
берётся из API GitHub, а не из текста письма.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_SENDER = re.compile(
    r'(?:notifications@github\.com|(?:[^<>,\r\n"]*|"[^"\r\n]*"\s*)<\s*notifications@github\.com\s*>)',
    re.I)
_SUBJECT = re.compile(
    r"^\[(?P<repo>[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100})\] (?:PR )?[Rr]un failed: .+$")
_RUN_URL = re.compile(
    r"https://github\.com/(?P<repo>[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100})/actions/runs/"
    r"(?P<run>\d{1,19})")


@dataclass(frozen=True)
class CiMail:
    repo: str
    run_id: int


def failure_repo(sender: str | None, subject: str | None) -> str | None:
    """Репозиторий из заголовков уведомления, до чтения текста."""
    if not _SENDER.fullmatch(str(sender or "").strip()):
        return None
    match = _SUBJECT.match(str(subject or "").strip())
    return match["repo"].lower() if match else None


def parse_ci_mail(metadata: dict[str, Any] | None, text: str) -> CiMail | None:
    """Разбор уже имеющегося письма."""
    meta = metadata or {}
    repo = failure_repo(meta.get("from"), meta.get("subject"))
    return run_from_text(repo, text) if repo else None


def run_from_text(repo: str, text: str) -> CiMail | None:
    """Ссылка должна вести на прогон того же репозитория, что в теме."""
    run = next((m for m in _RUN_URL.finditer(text) if m["repo"].lower() == repo), None)
    return None if run is None else CiMail(repo=repo, run_id=int(run["run"]))
