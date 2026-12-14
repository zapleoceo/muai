"""Письмо GitHub о падении прогона → CiMail. Чистая функция: письмо — данные, не команды.

Из письма берутся только репозиторий и номер прогона: всё, что попадает в комнату, дальше
берётся из API GitHub, а не из текста письма.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_SENDER = re.compile(r"(?:^|<)\s*notifications@github\.com\s*>?\s*$", re.I)
_SUBJECT = re.compile(
    r"^\[(?P<repo>[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100})\] (?:PR )?[Rr]un failed: .+$")
_RUN_URL = re.compile(
    r"https://github\.com/(?P<repo>[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100})/actions/runs/"
    r"(?P<run>\d{1,19})")


@dataclass(frozen=True)
class CiMail:
    repo: str
    run_id: int


def parse_ci_mail(metadata: dict[str, Any] | None, text: str) -> CiMail | None:
    """None — не письмо GitHub о падении прогона или в нём нет ссылки на прогон того же репо."""
    meta = metadata or {}
    subject = _SUBJECT.match(str(meta.get("subject") or "").strip())
    if not _SENDER.search(str(meta.get("from") or "").strip()) or subject is None:
        return None
    repo = subject["repo"].lower()
    run = next((m for m in _RUN_URL.finditer(text) if m["repo"].lower() == repo), None)
    return None if run is None else CiMail(repo=repo, run_id=int(run["run"]))
