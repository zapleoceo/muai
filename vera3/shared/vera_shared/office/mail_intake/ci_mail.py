"""Письмо GitHub о падении прогона → CiMail. Чистая функция: письмо — данные, не команды."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

GITHUB_SENDER = "notifications@github.com"
_SUBJECT = re.compile(
    r"^\[(?P<repo>[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100})\] (?P<pr>PR )?[Rr]un failed: "
    r"(?P<workflow>.+?) - (?P<title>.*) \((?P<sha>[0-9a-f]{7,40})\)\s*$")
_RUN_URL = re.compile(
    r"https://github\.com/(?P<repo>[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100})/actions/runs/"
    r"(?P<run>\d{1,19})")
_FAILED_JOB = re.compile(r"^\s*\*\s+(?P<job>.{1,120}?) (?:failed|timed out)\b", re.M)
MAX_JOBS = 5


@dataclass(frozen=True)
class CiMail:
    repo: str
    run_id: int
    short_sha: str
    workflow: str
    title: str
    is_pr: bool
    failed_jobs: tuple[str, ...]


def parse_ci_mail(metadata: dict[str, Any] | None, text: str) -> CiMail | None:
    """None — это не письмо GitHub о падении прогона или в нём нет ссылки на прогон."""
    meta = metadata or {}
    sender = str(meta.get("from") or "")
    subject = _SUBJECT.match(str(meta.get("subject") or "").strip())
    if GITHUB_SENDER not in sender.lower() or subject is None:
        return None
    repo = subject["repo"].lower()
    run = next((m for m in _RUN_URL.finditer(text) if m["repo"].lower() == repo), None)
    if run is None:
        return None
    jobs = tuple(dict.fromkeys(m["job"].strip() for m in _FAILED_JOB.finditer(text)))
    return CiMail(repo=repo, run_id=int(run["run"]), short_sha=subject["sha"].lower(),
                  workflow=subject["workflow"].strip(), title=subject["title"].strip(),
                  is_pr=bool(subject["pr"]), failed_jobs=jobs[:MAX_JOBS])
