"""Инструменты `vera/github`: репозитории, файлы, ветки, коммиты, поиск по коду."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from vera_hub.github_api import BAD_SHAPE, GithubApi, GithubFailure
from vera_hub.github_args import (
    FLAG,
    OFFSET,
    OWNER,
    PAGE,
    REPO,
    STR,
    Request,
    Tool,
    ToolInputError,
    ToolRefused,
    flag_arg,
    given,
    int_arg,
    obj_schema,
    page_args,
    path_arg,
    ref_arg,
    repo_name,
    repo_url,
    text_arg,
)
from vera_hub.github_shapes import ENTRY_F, REPO_F, pick

TEXT_MATCH = "application/vnd.github.text-match+json"
#: область поиска задаёт коннектор: второй `user:` или `repo:` расширил бы её на чужой код
_SCOPE = re.compile(r"\b(user|org|repo|owner|enterprise)\s*:", re.IGNORECASE)


def _offset(a: dict[str, Any]) -> None:
    int_arg(a, "offset", 0, 10**8, 0)


def _contents(a: dict[str, Any], required: bool = False) -> Request:
    path = quote(path_arg(a, required=required), safe="/")
    return Request("GET", f"{repo_url(a)}/contents/{path}", given(ref=ref_arg(a, "ref", False)))


def _file_read(a: dict[str, Any]) -> Request:
    _offset(a)
    return _contents(a, required=True)


def _commits(a: dict[str, Any]) -> Request:
    path = path_arg(a) if a.get("path") is not None else None
    return Request("GET", f"{repo_url(a)}/commits",
                   given(sha=ref_arg(a, "ref", False), path=path, **page_args(a)))


def _owned(repo: Any) -> bool:
    owner = repo.get("owner") if isinstance(repo, dict) else None
    login = owner.get("login") if isinstance(owner, dict) else None
    return isinstance(login, str) and login.lower() == OWNER


async def _repos_list(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    reply = await api.send(Request("GET", "/user/repos", {"affiliation": "owner",
                                                          "sort": "updated", **page_args(a)}))
    try:
        rows = reply.json()
    except ValueError:
        rows = None
    if not isinstance(rows, list):
        raise GithubFailure(BAD_SHAPE)
    return {"items": [pick(r, REPO_F, 4000) for r in rows if _owned(r)],
            "has_more": 'rel="next"' in reply.headers.get("link", "")}


async def _code_search(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    text = text_arg(a, "query", 200) or ""
    if _SCOPE.search(text):
        raise ToolInputError("query: without user:, org:, repo: (use the repo argument)")
    scope = f"repo:{OWNER}/{repo_name(a)}" if a.get("repo") is not None else f"user:{OWNER}"
    data = await api.json(Request("GET", "/search/code", {"q": f"{text} {scope}", **page_args(a)},
                                  accept=TEXT_MATCH))
    rows = data.get("items") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise GithubFailure(BAD_SHAPE)
    items = []
    for hit in rows:
        if not isinstance(hit, dict) or not _owned(hit.get("repository")):
            continue
        found = hit.get("text_matches")
        parts = [m["fragment"][:300] for m in (found if isinstance(found, list) else [])[:3]
                 if isinstance(m, dict) and isinstance(m.get("fragment"), str)]
        items.append({**pick(hit, (*ENTRY_F, "repository.name", "html_url")), "fragments": parts})
    return {"total": data.get("total_count"), "incomplete": data.get("incomplete_results") is True,
            "items": items}


async def _repo_create(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    body = {"name": repo_name(a, "name"), "private": flag_arg(a, "private", True),
            "auto_init": flag_arg(a, "auto_init", True),
            **given(description=text_arg(a, "description", 350, required=False))}
    # POST /user/repos создаёт у владельца токена: чужой токен завёл бы репозиторий не там
    if str(pick(await api.json(Request("GET", "/user")), ("login",)).get("login")).lower() != OWNER:
        raise ToolRefused(f"The token belongs to another account, not {OWNER}.")
    return pick(await api.json(Request("POST", "/user/repos", body=body)), REPO_F)


async def _repo_delete(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    repo = repo_name(a)
    if a.get("confirm") != f"{OWNER}/{repo}":
        raise ToolInputError(f"confirm: exactly '{OWNER}/{repo}'")
    await api.send(Request("DELETE", repo_url(a)))
    return {"deleted": f"{OWNER}/{repo}"}


_READ = "Contents: read"
_ADMIN = "Administration: write"
TOOLS = (
    Tool("repos_list", f"Repositories of {OWNER}, public and private, recently updated first.",
         obj_schema(PAGE), "Metadata: read", run=_repos_list),
    Tool("repo_get", "One repository: visibility, default branch, description.",
         obj_schema({"repo": REPO}, ("repo",)), "Metadata: read",
         build=lambda a: Request("GET", repo_url(a)), view="repo"),
    Tool("tree_list", "Files and folders at a path (root by default) on a ref.",
         obj_schema({"repo": REPO, "path": STR, "ref": STR}, ("repo",)), _READ,
         build=_contents, view="contents"),
    Tool("file_read", "Text of one file on a ref (default branch by default) and its blob sha. "
         "A long file comes in parts: pass next_offset as offset.",
         obj_schema({"repo": REPO, "path": STR, "ref": STR, "offset": OFFSET}, ("repo", "path")),
         _READ, build=_file_read, view="file"),
    Tool("code_search", f"Search code in the default branches of {OWNER} repositories, or in one "
         "repo. GitHub qualifiers such as path: and language: work.",
         obj_schema({"query": STR, "repo": REPO, **PAGE}, ("query",)), _READ, run=_code_search),
    Tool("branches_list", "Branches with head sha and protection flag.",
         obj_schema({"repo": REPO, **PAGE}, ("repo",)), _READ,
         build=lambda a: Request("GET", f"{repo_url(a)}/branches", page_args(a)), view="branches"),
    Tool("commits_list", "Commits on a ref, optionally touching a path.",
         obj_schema({"repo": REPO, "ref": STR, "path": STR, **PAGE}, ("repo",)), _READ,
         build=_commits, view="commits"),
    Tool("repo_create", f"Create a repository of {OWNER} (private by default). Keep auto_init: "
         "an empty repository has no branch to start from.",
         obj_schema({"name": REPO, "private": FLAG, "description": STR, "auto_init": FLAG},
                    ("name",)), _ADMIN, run=_repo_create, write=True),
    Tool("repo_delete", "Delete a repository. Works only for a repository the owner has approved "
         "by name (hub admin: a separate line `--allow-delete=<repo>` in the connector command); "
         f"`confirm` must be '{OWNER}/<repo>'. Ask the owner first.",
         obj_schema({"repo": REPO, "confirm": STR}, ("repo", "confirm")), _ADMIN,
         run=_repo_delete, write=True, destructive=True, owner_gate=True),
)
