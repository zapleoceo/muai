"""A wait for one check of one pull request: the commit it is pinned to and the words for its result."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from vera_shared.office.mail_intake import ci_github

log = logging.getLogger(__name__)
OWNER = "zapleoceo"
SHORT = 9


@dataclass(frozen=True, order=True)
class CiCheck:
    """What the card waits for. `head_sha` is always the one GitHub named, never the word of the holder."""
    repo: str
    pr: int
    check: str
    head_sha: str


@dataclass(frozen=True)
class CiVerdict:
    awaited: CiCheck
    outcome: Literal["green", "failed", "stale", "absent"]
    conclusion: str | None

    @property
    def text(self) -> str:
        on = self.awaited
        about = f"{on.repo}#{on.pr}, проверка «{on.check}», SHA {on.head_sha[:SHORT]}"
        return {"green": f"CI зелёный: {about}",
                "failed": f"Проверка упала ({self.conclusion}): {about}",
                "stale": f"SHA устарел, у PR новый коммит: {about}",
                "absent": f"В законченном прогоне CI нет проверки с таким именем, это не зелёный: {about}"}[self.outcome]


async def pin(repo: str, pr: int, check: str, head_sha: str | None = None) -> CiCheck | None:
    """The check on the current head of the PR; None if GitHub cannot name the head now."""
    try:
        async with ci_github.client() as http:
            head = await ci_github.pull_head(http, f"{OWNER}/{repo}", pr)
    except ci_github.GithubUnavailable as exc:
        log.warning("CI wait is not pinned: %s", exc)
        return None
    if head_sha and head_sha.lower() != head:
        raise ValueError(f"head_sha {head_sha} is not the head of {repo}#{pr}: GitHub has {head}; the wait is not set")
    return CiCheck(repo, pr, check, head)


def conflict_reason(pr: int, branch: str) -> str:
    return f"Возврат на доработку: PR #{pr} конфликтует с {branch}, влей её и сдай снова"
