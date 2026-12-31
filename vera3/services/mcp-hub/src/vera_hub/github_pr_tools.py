"""Инструменты `vera/github`: pull requests — чтение, правка, review, слияние."""
from __future__ import annotations

from typing import Any

from vera_hub.github_api import GithubApi
from vera_hub.github_args import (
    FLAG,
    NUM,
    OFFSET,
    PAGE,
    REPO,
    SHA,
    STR,
    Request,
    Tool,
    ToolInputError,
    ToolRefused,
    branch_arg,
    choice_arg,
    flag_arg,
    given,
    int_arg,
    obj_schema,
    page_args,
    repo_url,
    sha_arg,
    text_arg,
)
from vera_hub.github_checks import head_checks
from vera_hub.github_shapes import pick
from vera_hub.message_hints import GITHUB_BODY, GITHUB_REPLY

DIFF = "application/vnd.github.diff"
MAX_COMMENT = 60_000


def _url(a: dict[str, Any], kind: str = "pulls") -> str:
    return f"{repo_url(a)}/{kind}/{int_arg(a, 'number', 1, 10**9)}"


def _list(a: dict[str, Any]) -> Request:
    state = choice_arg(a, "state", ("open", "closed", "all"), "open")
    return Request("GET", f"{repo_url(a)}/pulls", {"state": state, **page_args(a)})


def _diff(a: dict[str, Any]) -> Request:
    int_arg(a, "offset", 0, 10**8, 0)
    return Request("GET", _url(a), accept=DIFF)


def _create(a: dict[str, Any]) -> Request:
    body = {"title": text_arg(a, "title", 256), "head": branch_arg(a, "head"),
            "base": branch_arg(a, "base"), "draft": flag_arg(a, "draft", False),
            **given(body=text_arg(a, "body", MAX_COMMENT, required=False))}
    return Request("POST", f"{repo_url(a)}/pulls", body=body)


def _edit(a: dict[str, Any]) -> Request:
    body = given(
        title=text_arg(a, "title", 256) if "title" in a else None,
        body=text_arg(a, "body", MAX_COMMENT, required=False),
        base=branch_arg(a, "base") if "base" in a else None,
        state=choice_arg(a, "state", ("open", "closed")) if "state" in a else None)
    if not body:
        raise ToolInputError("nothing to change: pass title, body, base or state")
    return Request("PATCH", _url(a), body=body)


def _comment(a: dict[str, Any]) -> Request:
    return Request("POST", f"{_url(a, 'issues')}/comments",
                   body={"body": text_arg(a, "body", MAX_COMMENT)})


def _review(a: dict[str, Any]) -> Request:
    event = choice_arg(a, "event", ("APPROVE", "REQUEST_CHANGES", "COMMENT"))
    text = text_arg(a, "body", MAX_COMMENT, required=event != "APPROVE")
    return Request("POST", f"{_url(a)}/reviews",
                   body={"event": event} | ({"body": text} if text else {}))


async def _merge(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    url, sha = _url(a), sha_arg(a) or ""
    body = {"merge_method": choice_arg(a, "method", ("merge", "squash", "rebase"), "squash"),
            "sha": sha, **given(commit_title=text_arg(a, "commit_title", 256, required=False))}
    head = pick(await api.json(Request("GET", url)), ("head.sha",)).get("head_sha")
    if head != sha:
        raise ToolRefused("The pull request head is not the sha you checked: read it again.",
                          head_sha=head)
    checks = await head_checks(api, repo_url(a), sha)
    if checks.failed or checks.unfinished:
        raise ToolRefused("Not merged: every check on the head must finish and pass first.",
                          failed=checks.failed, unfinished=checks.unfinished)
    merged = await api.json(Request("PUT", f"{url}/merge", body=body))
    return {**pick(merged, ("merged", "sha", "message")), "checks_passed": checks.total}


_ONE = {"repo": REPO, "number": NUM}
_KEY = ("repo", "number")
_READ, _WRITE = "Pull requests: read", "Pull requests: write"
TOOLS = (
    Tool("pr_list", "Pull requests (open by default). Long descriptions are cut: see pr_get.",
         obj_schema({"repo": REPO, "state": {"enum": ["open", "closed", "all"]}, **PAGE},
                    ("repo",)), _READ, build=_list, view="prs"),
    Tool("pr_get", "One pull request: branches, head sha, mergeability, description.",
         obj_schema(_ONE, _KEY), _READ, build=lambda a: Request("GET", _url(a)), view="pr"),
    Tool("pr_files", "Changed files of a pull request with per-file patch. A cut patch is named "
         "in `truncated`; the whole text is in pr_diff.",
         obj_schema({**_ONE, **PAGE}, _KEY), _READ,
         build=lambda a: Request("GET", f"{_url(a)}/files", page_args(a)), view="pr_files"),
    Tool("pr_diff", "Unified diff of a pull request. A long diff comes in parts: pass next_offset "
         "as offset.", obj_schema({**_ONE, "offset": OFFSET}, _KEY), _READ, build=_diff,
         view="diff"),
    Tool("pr_comments", "Conversation comments of a pull request.",
         obj_schema({**_ONE, **PAGE}, _KEY), _READ,
         build=lambda a: Request("GET", f"{_url(a, 'issues')}/comments", page_args(a)),
         view="comments"),
    Tool("pr_reviews", "Reviews of a pull request: who, verdict, text, commit.",
         obj_schema({**_ONE, **PAGE}, _KEY), _READ,
         build=lambda a: Request("GET", f"{_url(a)}/reviews", page_args(a)), view="reviews"),
    Tool("pr_review_comments", "Review comments on lines of code in a pull request.",
         obj_schema({**_ONE, **PAGE}, _KEY), _READ,
         build=lambda a: Request("GET", f"{_url(a)}/comments", page_args(a)),
         view="line_comments"),
    Tool("pr_create", "Open a pull request from head branch into base branch.",
         obj_schema({"repo": REPO, "title": STR, "head": STR, "base": STR, "body": GITHUB_BODY,
                     "draft": FLAG}, ("repo", "title", "head", "base")), _WRITE,
         build=_create, view="pr", write=True),
    Tool("pr_edit", "Change title, body or base of a pull request; state closes or reopens it.",
         obj_schema({**_ONE, "title": STR, "body": GITHUB_BODY, "base": STR,
                     "state": {"enum": ["open", "closed"]}}, _KEY), _WRITE,
         build=_edit, view="pr", write=True),
    Tool("pr_update_branch", "Merge the base branch into the pull request branch. `sha` is the "
         "pull request head you read.", obj_schema({**_ONE, "sha": SHA}, (*_KEY, "sha")), _WRITE,
         build=lambda a: Request("PUT", f"{_url(a)}/update-branch",
                                 body={"expected_head_sha": sha_arg(a)}), view="note", write=True),
    Tool("pr_comment", "Add a conversation comment to a pull request.",
         obj_schema({**_ONE, "body": GITHUB_REPLY}, (*_KEY, "body")), _WRITE, build=_comment,
         view="comment", write=True),
    Tool("pr_review", "Submit a review: APPROVE, REQUEST_CHANGES or COMMENT (body needed except "
         "for APPROVE). The hub works as the owner's account, and GitHub refuses APPROVE and "
         "REQUEST_CHANGES on that account's own pull requests: use COMMENT there.",
         obj_schema({**_ONE, "event": {"enum": ["APPROVE", "REQUEST_CHANGES", "COMMENT"]},
                     "body": GITHUB_REPLY}, (*_KEY, "event")), _WRITE, build=_review, view="review",
         write=True),
    Tool("pr_merge", "Merge a pull request. `sha` must be the head you checked. Refused while any "
         "check on that head is failed or unfinished; the answer names them. checks_passed: 0 "
         "means the head has no checks at all.",
         obj_schema({**_ONE, "sha": SHA, "method": {"enum": ["merge", "squash", "rebase"]},
                     "commit_title": STR}, (*_KEY, "sha")),
         "Contents: write, Actions: read, Commit statuses: read", run=_merge, write=True,
         destructive=True),
)
