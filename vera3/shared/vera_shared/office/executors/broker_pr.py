"""Pull request for a branch the broker executor pushed (event workspace.published).

The broker pushes `office/<project_key>/run-<id>` with a per-repo deploy key; opening the pull
request needs the GitHub API, so Office does it with its own token file. Without a token or a
repository mapping the branch stays pushed and the checkpoint names it instead of a PR.
A lost answer or a 422 may hide a PR that exists, so the open PR is then looked up by branch.
A rework that continued the branch of the previous PR updated that PR, and no new one is opened. A rework
that started from the base branch gets a new PR that names the previous one.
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
from vera_shared.office.executors.broker_instructions import UNCHECKED, NeedsRework, review_notice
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
    """notice — what a person must read before the merge (broker_instructions.py)."""
    url: str | None
    reason: str | None = None
    notice: str | None = None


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


async def _find_open(client: httpx.AsyncClient, repo: str, branch: str) -> PullRequest:
    r = await client.get(f"{API}/repos/{repo}/pulls",
                         params={"state": "open", "head": f"{repo.split('/')[0]}:{branch}"})
    unknown = PullRequest(None, "github_lookup_unknown")
    if r.status_code != 200:
        return unknown
    items = r.json()
    if not isinstance(items, list):
        return unknown
    uncertain = "next" in r.links
    for item in items:
        head = item.get("head") if isinstance(item, dict) else None
        if not isinstance(head, dict) or not isinstance(head.get("ref"), str):
            uncertain = True
            continue
        if head["ref"] != branch:
            continue
        source = head.get("repo")
        name = source.get("full_name") if isinstance(source, dict) else None
        if not isinstance(name, str):
            uncertain = True
        elif name.casefold() == repo.casefold():
            url = _pr_url(item)
            if _number(url, repo):
                return PullRequest(url)
            uncertain = True
    return unknown if uncertain else PullRequest(None, "github_pr_absent")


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


@dataclass(frozen=True)
class OwnPull:
    """A PR whose branch a broker executor pushed. base_sha is where the target branch stood."""
    open: bool
    branch: str
    sha: str
    base: str
    base_sha: str


async def read_own_pull(client: httpx.AsyncClient, repo: str, project: str, task_id: str,
                        number: int) -> OwnPull | None:
    """None: another card, a branch of a person, a live agent or a fork, or GitHub gave no usable answer."""
    try:
        r = await client.get(f"{API}/repos/{repo}/pulls/{number}")
        pull = r.raise_for_status().json()
        head, base = pull["head"], pull["base"]
        if ((head["repo"] or {}).get("full_name", "").casefold() != repo.casefold()
                or not re.fullmatch(rf"office/{re.escape(project)}/run-[1-9]\d{{0,18}}", head["ref"])
                or public_ref(task_id) not in f"{pull['title']} {pull.get('body') or ''}"):
            return None
        return OwnPull(pull["state"] == "open", head["ref"], head["sha"], base["ref"], base["sha"])
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        log.warning("office PR #%s not read: %s", number, type(exc).__name__)
        return None


async def previous_pull(project: str, task_id: str, url: str | None, *,
                        transport: httpx.AsyncBaseTransport | None = None) -> OwnPull | None:
    """The PR a card handed in earlier, read now."""
    repo, token = github_repos().get(project), _token()
    number = _number(url, repo) if repo else None
    if repo is None or token is None or number is None:
        return None
    async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=transport, headers=github_headers(token),
                                 follow_redirects=False) as client:
        return await read_own_pull(client, repo, project, task_id, number)


async def open_pull_request(published: dict, base_branch: str, task_id: str,
                            replaces: str | None = None, *, incomplete: bool = False,
                            transport: httpx.AsyncBaseTransport | None = None) -> PullRequest:
    """Failures become a reason for the checkpoint; the token and API text are never logged.
    A run that pushed to the branch of `replaces` has its PR already, unless it was closed meanwhile."""
    branch = published.get("branch")
    repo = github_repos().get(str(published.get("project_key") or ""))
    token = _token()
    if not branch:
        return PullRequest(None, "no_branch")
    if repo is None:
        return PullRequest(None, "repo_unmapped", UNCHECKED)
    if token is None:
        return PullRequest(None, "token_missing", UNCHECKED)
    old = _number(replaces, repo)
    pr = PullRequest(None, "github_unavailable")
    notice: str | None = UNCHECKED
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=transport,
                                     headers=github_headers(token),
                                     follow_redirects=False) as client:
            project = str(published["project_key"])
            past = await read_own_pull(client, repo, project, task_id, old) if old is not None else None
            if past is not None and past.branch == branch:   # the whole PR is reviewed, not one commit
                published, base_branch = {**published, "base_sha": past.base_sha}, past.base
            result = await review_notice(client, f"{API}/repos/{repo}", published, incomplete=incomplete)
            if isinstance(result, NeedsRework):
                return PullRequest(None, "needs_rework", result.reason)
            notice = result
            if past is not None and past.branch == branch and past.open:
                return PullRequest(replaces, notice=notice)
            pr = await _create(client, repo, {
                "title": publish_message(task_id), "head": branch, "base": base_branch,
                "body": pull_request_body(task_id, notice, old), "draft": False})
            if pr.url is None and pr.reason in LOOKUP_REASONS:
                pr = PullRequest(None, "github_lookup_unknown")
                pr = await _find_open(client, repo, str(branch))
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        log.warning("office PR lookup failed: %s", type(exc).__name__)
    if pr.url:
        return PullRequest(pr.url, notice=notice)
    log.warning("office PR for %s not opened: %s", public_ref(task_id), pr.reason)
    return PullRequest(None, pr.reason, notice)
