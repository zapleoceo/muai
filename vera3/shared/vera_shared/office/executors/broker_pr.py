"""Pull request for a branch the broker executor pushed (event workspace.published).

The broker pushes `office/<project_key>/run-<id>` with a per-repo deploy key; opening the pull
request needs the GitHub API, so Office does it with its own token file. Without a token or a
repository mapping the branch stays pushed and the checkpoint names it instead of a PR.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

API = "https://api.github.com"
TOKEN_FILE_ENV = "OFFICE_GITHUB_TOKEN_FILE"
REPOS_ENV = "OFFICE_BROKER_GITHUB_REPOS"
TIMEOUT_S = 20.0


@dataclass(frozen=True)
class PullRequest:
    url: str | None
    reason: str | None = None


def github_repos(raw: str | None = None) -> dict[str, str]:
    """`vera3=owner/repo,aibroker=owner/other` → {project_key: owner/repo}; bad entries are dropped."""
    out: dict[str, str] = {}
    for part in (raw if raw is not None else os.environ.get(REPOS_ENV, "")).split(","):
        key, _, repo = part.strip().partition("=")
        if key and repo.count("/") == 1 and all(repo.split("/")):
            out[key.strip()] = repo.strip()
    return out


def _token() -> str | None:
    path = os.environ.get(TOKEN_FILE_ENV, "")
    if not path:
        return None
    try:
        return Path(path).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


async def open_pull_request(published: dict, base_branch: str, task_id: str, title: str,
                            *, transport: httpx.AsyncBaseTransport | None = None) -> PullRequest:
    """Never raises: the reason goes to the checkpoint; the token and API text are never logged."""
    branch = published.get("branch")
    repo = github_repos().get(str(published.get("project_key") or ""))
    token = _token()
    if not branch:
        return PullRequest(None, "no_branch")
    if repo is None:
        return PullRequest(None, "repo_unmapped")
    if token is None:
        return PullRequest(None, "token_missing")
    body = {"title": title[:200] or f"office {task_id}", "head": branch, "base": base_branch,
            "body": f"Офис: карточка `{task_id}`. Ветку подготовил серверный исполнитель брокера; "
                    "нужна проверка DOT перед слиянием.", "draft": False}
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=transport,
                                     follow_redirects=False) as client:
            r = await client.post(f"{API}/repos/{repo}/pulls", json=body, headers=headers)
    except httpx.HTTPError as exc:
        log.warning("office PR for %s failed: %s", task_id, type(exc).__name__)
        return PullRequest(None, "github_unavailable")
    if r.status_code == 201:
        return PullRequest(str(r.json().get("html_url") or "") or None)
    log.warning("office PR for %s refused: HTTP %s", task_id, r.status_code)
    return PullRequest(None, f"github_http_{r.status_code}")
