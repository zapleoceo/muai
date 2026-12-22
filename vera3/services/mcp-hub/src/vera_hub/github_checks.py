"""Проверки головы PR перед слиянием: чем закончился CI на конкретном коммите."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from vera_hub.github_api import GithubApi, GithubFailure

_PASSED = ("success", "neutral", "skipped")


@dataclass
class HeadChecks:
    total: int = 0
    failed: list[str] = field(default_factory=list)
    unfinished: list[str] = field(default_factory=list)

    def add(self, name: Any, finished: bool, passed: bool) -> None:
        self.total += 1
        if not finished:
            self.unfinished.append(str(name)[:200])
        elif not passed:
            self.failed.append(str(name)[:200])


async def head_checks(api: GithubApi, base: str, sha: str) -> HeadChecks:
    """Все проверки коммита: check runs и commit statuses. Незнакомый итог — не пройдено."""
    out = HeadChecks()
    try:
        runs = await api.pages(f"{base}/commits/{sha}/check-runs", "check_runs",
                               {"filter": "latest"})
    except GithubFailure as exc:
        if exc.status != 403:
            raise
        # В приватном репозитории fine-grained token не читает check runs: права Checks у
        # таких токенов нет. Остаются запуски Actions — тот же CI, но без сторонних приложений.
        runs = await api.pages(f"{base}/actions/runs", "workflow_runs", {"head_sha": sha})
    for run in runs:
        out.add(run.get("name"), run.get("status") == "completed", run.get("conclusion") in _PASSED)
    for status in await api.pages(f"{base}/commits/{sha}/status", "statuses", {}):
        state = status.get("state")
        out.add(status.get("context"), state != "pending", state == "success")
    return out
