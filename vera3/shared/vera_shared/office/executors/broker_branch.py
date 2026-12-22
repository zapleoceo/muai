"""Did the branch reach GitHub when the broker does not know (workspace_publish_unconfirmed)?

One read of refs by the exact branch name. `matching-refs` answers 200 with an empty list when the
branch is absent, while a repository the token cannot see answers 404, so a missing right never
looks like a missing branch. Anything unclear is `unknown`, never `absent`.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Literal

import httpx

from vera_shared.office.executors.broker_pr import (
    API,
    TIMEOUT_S,
    _token,
    github_headers,
    github_repos,
)

log = logging.getLogger(__name__)

BranchState = Literal["confirmed", "other_commit", "absent", "unknown"]
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,199}")


def _state(refs: Any, branch: str, sha: str) -> BranchState:
    if not isinstance(refs, list):
        return "unknown"
    for item in refs:
        # the answer also lists longer names: run-1 matches run-10
        if isinstance(item, dict) and item.get("ref") == f"refs/heads/{branch}":
            target = item.get("object")
            found = target.get("sha") if isinstance(target, dict) else None
            if not isinstance(found, str):
                return "unknown"
            return "confirmed" if found == sha else "other_commit"
    return "absent"


async def look_up_branch(published: dict[str, Any], *,
                         transport: httpx.AsyncBaseTransport | None = None) -> BranchState:
    """The token and GitHub's text are never logged."""
    branch, sha = str(published.get("branch") or ""), str(published.get("head_sha") or "")
    repo, token = github_repos().get(str(published.get("project_key") or "")), _token()
    if repo is None or token is None or not _BRANCH.fullmatch(branch) or ".." in branch:
        return "unknown"
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=transport,
                                     headers=github_headers(token),
                                     follow_redirects=False) as client:
            r = await client.get(f"{API}/repos/{repo}/git/matching-refs/heads/{branch}")
            if r.status_code == 200:
                return _state(r.json(), branch, sha)
            log.warning("office branch lookup -> %s", r.status_code)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        log.warning("office branch lookup failed: %s", type(exc).__name__)
    return "unknown"
