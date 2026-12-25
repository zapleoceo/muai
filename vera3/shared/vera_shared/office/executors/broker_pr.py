"""Pull request for a branch the broker executor pushed (event workspace.published).

The broker pushes `office/<project_key>/run-<id>` with a per-repo deploy key; opening the pull
request needs the GitHub API, so Office does it with its own token file. Without a token or a
repository mapping the branch stays pushed and the checkpoint names it instead of a PR.
A lost answer or a 422 may hide a PR that exists, so the open PR is then looked up by branch.
A rework starts from the base branch, so its new PR names the previous one, and Office then closes the
previous one with a link. It closes only its own branches: a PR of a person or a live agent stays open.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from vera_shared import flags
from vera_shared.office.executors.broker_instructions import UNCHECKED, review_notice
from vera_shared.office.executors.broker_public import (
    public_ref,
    publish_message,
    pull_request_body,
)

log = logging.getLogger(__name__)

API = "https://api.github.com"
TOKEN_FILE_ENV = "OFFICE_GITHUB_TOKEN_FILE"
REPOS_ENV = "OFFICE_BROKER_GITHUB_REPOS"
TIMEOUT_S = 20.0
#: answers after which the PR may exist all the same
LOOKUP_REASONS = frozenset({"github_unavailable", "github_bad_answer", "github_http_422",
                            "github_http_500", "github_http_502", "github_http_503",
                            "github_http_504"})


@dataclass(frozen=True)
class PullRequest:
    """notice — what a person must read before the merge (broker_instructions.py),
    left_open — the previous PR that a person has to close."""
    url: str | None
    reason: str | None = None
    notice: str | None = None
    left_open: int | None = None


def github_repos(raw: str | None = None) -> dict[str, str]:
    """`vera3=owner/repo,aibroker=owner/other` → {project_key: owner/repo}; bad entries are dropped."""
    out: dict[str, str] = {}
    for part in (raw if raw is not None else flags.text(REPOS_ENV)).split(","):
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
    except (OSError, ValueError):  # ValueError: the file is not UTF-8 text
        return None


def github_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def _pr_url(item: Any) -> str | None:
    url = item.get("html_url") if isinstance(item, dict) else None
    return url if isinstance(url, str) and url.startswith("https://") else None


async def _find_open(client: httpx.AsyncClient, repo: str, branch: str) -> str | None:
    r = await client.get(f"{API}/repos/{repo}/pulls",
                         params={"state": "open", "head": f"{repo.split('/')[0]}:{branch}"})
    items = r.json() if r.status_code == 200 else None
    for item in items if isinstance(items, list) else ():
        # GitHub ignores a head filter it cannot parse and lists every open PR.
        head = item.get("head") if isinstance(item, dict) else None
        if isinstance(head, dict) and head.get("ref") == branch:
            return _pr_url(item)
    return None


async def _create(client: httpx.AsyncClient, repo: str, body: dict[str, Any]) -> PullRequest:
    try:
        r = await client.post(f"{API}/repos/{repo}/pulls", json=body)
        if r.status_code == 201 and (url := _pr_url(r.json())):
            return PullRequest(url)
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("office PR request failed: %s", type(exc).__name__)
        return PullRequest(None, "github_unavailable")
    return PullRequest(None, "github_bad_answer" if r.status_code == 201
                       else f"github_http_{r.status_code}")


def _number(url: str | None, repo: str) -> int | None:
    found = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/(\d{1,7})", url or "")
    return int(found[2]) if found and found[1].casefold() == repo.casefold() else None


async def _close_replaced(client: httpx.AsyncClient, repo: str, project: str, task_id: str, old: int,
                          new: int) -> bool:
    """False: the previous PR is still open. The new one exists already, so a person closes the old one."""
    try:
        r = await client.get(f"{API}/repos/{repo}/pulls/{old}")
        pull = r.raise_for_status().json()
        head = pull["head"]
        if pull["state"] != "open":
            return True
        if ((head["repo"] or {}).get("full_name", "").casefold() != repo.casefold()
                or not re.fullmatch(rf"office/{re.escape(project)}/run-\d+", head["ref"])
                or public_ref(task_id) not in f"{pull['title']} {pull.get('body') or ''}"):
            log.warning("office PR #%s is not a run of this card, left open", old)
            return False
        r = await client.post(f"{API}/repos/{repo}/issues/{old}/comments", json={"body": f"Заменён на #{new}."})
        r.raise_for_status()
        r = await client.patch(f"{API}/repos/{repo}/pulls/{old}", json={"state": "closed"})
        r.raise_for_status()
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        log.warning("office PR #%s replaced by #%s is not closed: %s", old, new, type(exc).__name__)
        return False
    return True


async def open_pull_request(published: dict, base_branch: str, task_id: str,
                            replaces: str | None = None, *, transport: httpx.AsyncBaseTransport | None = None) -> PullRequest:
    """Failures become a reason for the checkpoint; the token and API text are never logged."""
    branch = published.get("branch")
    repo = github_repos().get(str(published.get("project_key") or ""))
    token = _token()
    if not branch:
        return PullRequest(None, "no_branch")
    if repo is None:
        return PullRequest(None, "repo_unmapped", UNCHECKED)
    if token is None:
        return PullRequest(None, "token_missing", UNCHECKED)
    old, left_open = _number(replaces, repo), None
    pr = PullRequest(None, "github_unavailable")
    notice: str | None = UNCHECKED
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=transport,
                                     headers=github_headers(token),
                                     follow_redirects=False) as client:
            notice = await review_notice(client, f"{API}/repos/{repo}", published)
            pr = await _create(client, repo, {
                "title": publish_message(task_id), "head": branch, "base": base_branch,
                "body": pull_request_body(task_id, notice, old), "draft": False})
            if pr.url is None and pr.reason in LOOKUP_REASONS:
                pr = PullRequest(await _find_open(client, repo, str(branch)), pr.reason)
            new = _number(pr.url, repo)
            if old is not None and new is not None and old != new and not await _close_replaced(
                    client, repo, str(published["project_key"]), task_id, old, new):
                left_open = old
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        log.warning("office PR lookup failed: %s", type(exc).__name__)
    if pr.url:
        return PullRequest(pr.url, notice=notice, left_open=left_open)
    log.warning("office PR for %s not opened: %s", public_ref(task_id), pr.reason)
    return PullRequest(None, pr.reason, notice)
