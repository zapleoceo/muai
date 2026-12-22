"""Инструменты коннектора `vera/github`: схемы, проверка аргументов, запрос к GitHub REST.

Все пути строятся внутри одной организации (`ORG`): имя репозитория — только имя, без
владельца; путь файла и ветка проверяются до запроса. Неверные аргументы до GitHub не доходят.
"""
from __future__ import annotations

import base64
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

ORG = "zapleoceo"
JSON = "application/vnd.github+json"
DIFF = "application/vnd.github.diff"
MAX_WRITE = 700_000  # байт текста в одном file_put (тело вызова хаба — до 1 МБ)

_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_REF = re.compile(r"[A-Za-z0-9._/-]{1,200}")
_SHA = re.compile(r"[0-9a-f]{40}")
_SEGMENT = re.compile(r"[^\x00-\x1f\x7f/\\]{1,255}")


class ToolInputError(ValueError):
    """Аргументы инструмента не прошли проверку: до GitHub запрос не идёт."""


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    query: dict[str, Any] | None = None
    body: Any = None
    accept: str = JSON


def repo_name(args: dict[str, Any], key: str = "repo") -> str:
    value = args.get(key)
    if isinstance(value, str) and value.lower().startswith(f"{ORG}/"):
        value = value[len(ORG) + 1:]
    if (not isinstance(value, str) or not _REPO.fullmatch(value) or value in {".", ".."}
            or value.lower().endswith(".git")):
        raise ToolInputError(f"{key}: repository name inside {ORG} (A-Z a-z 0-9 . _ -)")
    return value


def _ref(args: dict[str, Any], key: str, required: bool = True) -> str | None:
    value = args.get(key)
    if value is None and not required:
        return None
    if (not isinstance(value, str) or not _REF.fullmatch(value) or ".." in value or "//" in value
            or value.startswith(("-", "/")) or value.endswith(("/", ".lock", "."))):
        raise ToolInputError(f"{key}: branch, tag or commit sha")
    return value


def _sha(args: dict[str, Any], key: str, required: bool = True) -> str | None:
    value = args.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ToolInputError(f"{key}: full 40-character commit/blob sha")
    return value


def _path(args: dict[str, Any], key: str = "path", required: bool = True) -> str:
    value = args.get(key)
    if value in (None, "") and not required:
        return ""
    if not isinstance(value, str) or not 0 < len(value) <= 1000:
        raise ToolInputError(f"{key}: file path inside the repository")
    parts = value.split("/")
    if any(p in ("", ".", "..") or not _SEGMENT.fullmatch(p) for p in parts):
        raise ToolInputError(f"{key}: relative path without '.', '..', empty or control parts")
    return "/".join(quote(p, safe="") for p in parts)


def _int(args: dict[str, Any], key: str, lo: int, hi: int, default: int | None = None) -> int:
    value = args.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
        raise ToolInputError(f"{key}: integer {lo}..{hi}")
    return value


def _text(args: dict[str, Any], key: str, limit: int, required: bool = True) -> str | None:
    value = args.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value.strip()) or len(value) > limit:
        raise ToolInputError(f"{key}: text up to {limit} chars" + (", not empty" if required else ""))
    return value


def _choice(args: dict[str, Any], key: str, options: tuple[str, ...], default: str | None) -> str:
    value = args.get(key, default)
    if value not in options:
        raise ToolInputError(f"{key}: one of {', '.join(options)}")
    return value


def _flag(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise ToolInputError(f"{key}: true or false")
    return value


def _page(args: dict[str, Any]) -> dict[str, int]:
    return {"per_page": _int(args, "per_page", 1, 100, 30), "page": _int(args, "page", 1, 50, 1)}


def _r(args: dict[str, Any]) -> str:
    return f"/repos/{ORG}/{quote(repo_name(args), safe='')}"


def _q(**items: Any) -> dict[str, Any]:
    return {k: v for k, v in items.items() if v is not None}


# --- запросы по инструментам -------------------------------------------------------------

def _repos_list(a):
    return Request("GET", f"/orgs/{ORG}/repos", {"type": "all", "sort": "updated", **_page(a)})


def _contents(a):
    ref = _ref(a, "ref", required=False)
    return Request("GET", f"{_r(a)}/contents/{_path(a, required=False)}", _q(ref=ref))


def _file_read(a):
    ref = _ref(a, "ref", required=False)
    return Request("GET", f"{_r(a)}/contents/{_path(a)}", _q(ref=ref))


def _commits_list(a):
    ref, path = _ref(a, "ref", required=False), a.get("path")
    if path is not None:
        _path(a)
    return Request("GET", f"{_r(a)}/commits", _q(sha=ref, path=path, **_page(a)))


def _pr_list(a):
    state = _choice(a, "state", ("open", "closed", "all"), "open")
    return Request("GET", f"{_r(a)}/pulls", {"state": state, **_page(a)})


def _pr(a, tail: str = "", accept: str = JSON, query: dict[str, Any] | None = None):
    return Request("GET", f"{_r(a)}/pulls/{_int(a, 'number', 1, 10**9)}{tail}", query, None, accept)


def _ci_runs(a):
    branch = _ref(a, "branch", required=False)
    head_sha = _sha(a, "head_sha", required=False)
    status = a.get("status")
    if status is not None:
        _choice(a, "status", ("queued", "in_progress", "completed", "success", "failure",
                              "cancelled", "skipped", "action_required"), None)
    return Request("GET", f"{_r(a)}/actions/runs",
                   _q(branch=branch, head_sha=head_sha, status=status, **_page(a)))


def _branch_create(a):
    branch = _ref(a, "branch")
    return Request("POST", f"{_r(a)}/git/refs", body={"ref": f"refs/heads/{branch}",
                                                      "sha": _sha(a, "from_sha")})


def _file_put(a):
    content = a.get("content")
    if not isinstance(content, str) or len(content.encode()) > MAX_WRITE:
        raise ToolInputError(f"content: UTF-8 text up to {MAX_WRITE} bytes")
    body = {"message": _text(a, "message", 2000), "branch": _ref(a, "branch"),
            "content": base64.b64encode(content.encode()).decode()}
    if (sha := _sha(a, "sha", required=False)) is not None:
        body["sha"] = sha
    return Request("PUT", f"{_r(a)}/contents/{_path(a)}", body=body)


def _file_delete(a):
    body = {"message": _text(a, "message", 2000), "branch": _ref(a, "branch"),
            "sha": _sha(a, "sha")}
    return Request("DELETE", f"{_r(a)}/contents/{_path(a)}", body=body)


def _pr_create(a):
    body = {"title": _text(a, "title", 256), "head": _ref(a, "head"), "base": _ref(a, "base"),
            "draft": _flag(a, "draft", False)}
    if (text := _text(a, "body", 60000, required=False)) is not None:
        body["body"] = text
    return Request("POST", f"{_r(a)}/pulls", body=body)


def _pr_comment(a):
    return Request("POST", f"{_r(a)}/issues/{_int(a, 'number', 1, 10**9)}/comments",
                   body={"body": _text(a, "body", 60000)})


def _pr_review(a):
    event = _choice(a, "event", ("APPROVE", "REQUEST_CHANGES", "COMMENT"), None)
    text = _text(a, "body", 60000, required=event != "APPROVE")
    body = {"event": event} | ({"body": text} if text else {})
    return Request("POST", f"{_r(a)}/pulls/{_int(a, 'number', 1, 10**9)}/reviews", body=body)


def _pr_merge(a):
    body = {"merge_method": _choice(a, "method", ("merge", "squash", "rebase"), "squash"),
            "sha": _sha(a, "sha")}  # сливается только проверенная голова PR
    if (title := _text(a, "commit_title", 256, required=False)) is not None:
        body["commit_title"] = title
    return Request("PUT", f"{_r(a)}/pulls/{_int(a, 'number', 1, 10**9)}/merge", body=body)


def _repo_create(a):
    body = {"name": repo_name(a, "name"), "private": _flag(a, "private", True),
            "auto_init": _flag(a, "auto_init", True)}
    if (text := _text(a, "description", 350, required=False)) is not None:
        body["description"] = text
    return Request("POST", f"/orgs/{ORG}/repos", body=body)


def _repo_delete(a):
    repo = repo_name(a)
    if a.get("confirm") != f"{ORG}/{repo}":
        raise ToolInputError(f"confirm: exactly '{ORG}/{repo}'")
    return Request("DELETE", _r(a))


# --- описания ------------------------------------------------------------------------------

def _obj(props: dict[str, Any] | None = None, required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": props or {}, "required": list(required),
            "additionalProperties": False}


_S = {"type": "string"}
REPO = {"type": "string", "description": f"repository name inside {ORG}"}
NUM = {"type": "integer", "minimum": 1, "description": "pull request number"}
SHA = {"type": "string", "description": "full 40-character sha"}
PAGE = {"per_page": {"type": "integer", "minimum": 1, "maximum": 100},
        "page": {"type": "integer", "minimum": 1, "maximum": 50}}


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    build: Callable[[dict[str, Any]], Request]
    view: str
    permission: str
    write: bool = False
    destructive: bool = False

    def request(self, args: dict[str, Any]) -> Request:
        """Лишние аргументы — ошибка, не тихий пропуск."""
        extra = set(args) - set(self.schema.get("properties", {}))
        if extra:
            raise ToolInputError(f"unknown arguments: {', '.join(sorted(extra))}")
        missing = [k for k in self.schema.get("required", []) if k not in args]
        if missing:
            raise ToolInputError(f"missing arguments: {', '.join(missing)}")
        return self.build(args)

    def spec(self) -> dict[str, Any]:
        hints = {"readOnlyHint": not self.write, "destructiveHint": self.destructive,
                 "openWorldHint": True}
        return {"name": self.name, "description": self.description, "inputSchema": self.schema,
                "annotations": hints}


READ_TOOLS = (
    Tool("repos_list", f"Repositories of the {ORG} GitHub org, recently updated first.",
         _obj(PAGE), _repos_list, "repos", "Metadata: read"),
    Tool("repo_get", "One repository: visibility, default branch, description.",
         _obj({"repo": REPO}, ("repo",)), lambda a: Request("GET", _r(a)), "repo", "Metadata: read"),
    Tool("tree_list", "Files and folders at a path (root by default) on a ref.",
         _obj({"repo": REPO, "path": _S, "ref": _S}, ("repo",)), _contents, "contents",
         "Contents: read"),
    Tool("file_read", "Text of one file on a ref (default branch by default) and its blob sha.",
         _obj({"repo": REPO, "path": _S, "ref": _S}, ("repo", "path")), _file_read, "file",
         "Contents: read"),
    Tool("branches_list", "Branches with head sha and protection flag.",
         _obj({"repo": REPO, **PAGE}, ("repo",)),
         lambda a: Request("GET", f"{_r(a)}/branches", _page(a)), "branches", "Contents: read"),
    Tool("commits_list", "Commits on a ref, optionally touching a path.",
         _obj({"repo": REPO, "ref": _S, "path": _S, **PAGE}, ("repo",)), _commits_list, "commits",
         "Contents: read"),
    Tool("pr_list", "Pull requests (open by default).",
         _obj({"repo": REPO, "state": {"enum": ["open", "closed", "all"]}, **PAGE}, ("repo",)),
         _pr_list, "prs", "Pull requests: read"),
    Tool("pr_get", "One pull request: branches, head sha, mergeability, description.",
         _obj({"repo": REPO, "number": NUM}, ("repo", "number")), _pr, "pr",
         "Pull requests: read"),
    Tool("pr_files", "Changed files of a pull request with per-file patch.",
         _obj({"repo": REPO, "number": NUM, **PAGE}, ("repo", "number")),
         lambda a: _pr(a, "/files", query=_page(a)), "pr_files", "Pull requests: read"),
    Tool("pr_diff", "Unified diff of a pull request (truncated for very large PRs).",
         _obj({"repo": REPO, "number": NUM}, ("repo", "number")),
         lambda a: _pr(a, accept=DIFF), "diff", "Pull requests: read"),
    Tool("pr_comments", "Conversation comments of a pull request.",
         _obj({"repo": REPO, "number": NUM, **PAGE}, ("repo", "number")),
         lambda a: Request("GET", f"{_r(a)}/issues/{_int(a, 'number', 1, 10**9)}/comments",
                           _page(a)), "comments", "Pull requests: read"),
    Tool("ci_runs", "GitHub Actions runs, filter by branch, head sha or status.",
         _obj({"repo": REPO, "branch": _S, "head_sha": SHA, "status": _S, **PAGE}, ("repo",)),
         _ci_runs, "runs", "Actions: read"),
    Tool("ci_jobs", "Jobs and steps of one Actions run.",
         _obj({"repo": REPO, "run_id": {"type": "integer", "minimum": 1}}, ("repo", "run_id")),
         lambda a: Request("GET", f"{_r(a)}/actions/runs/{_int(a, 'run_id', 1, 2**53)}/jobs"),
         "jobs", "Actions: read"),
)

WRITE_TOOLS = (
    Tool("branch_create", "Create a branch from a commit sha.",
         _obj({"repo": REPO, "branch": _S, "from_sha": SHA}, ("repo", "branch", "from_sha")),
         _branch_create, "ref", "Contents: write", write=True),
    Tool("file_put", "Commit one text file to a branch (create, or update with its current "
         "blob sha from file_read).",
         _obj({"repo": REPO, "path": _S, "branch": _S, "message": _S, "content": _S, "sha": SHA},
              ("repo", "path", "branch", "message", "content")),
         _file_put, "commit", "Contents: write", write=True),
    Tool("file_delete", "Commit removal of one file from a branch (needs its blob sha).",
         _obj({"repo": REPO, "path": _S, "branch": _S, "message": _S, "sha": SHA},
              ("repo", "path", "branch", "message", "sha")),
         _file_delete, "commit", "Contents: write", write=True),
    Tool("pr_create", "Open a pull request from head branch into base branch.",
         _obj({"repo": REPO, "title": _S, "head": _S, "base": _S, "body": _S,
               "draft": {"type": "boolean"}}, ("repo", "title", "head", "base")),
         _pr_create, "pr", "Pull requests: write", write=True),
    Tool("pr_comment", "Add a conversation comment to a pull request.",
         _obj({"repo": REPO, "number": NUM, "body": _S}, ("repo", "number", "body")),
         _pr_comment, "comment", "Pull requests: write", write=True),
    Tool("pr_review", "Submit a review: APPROVE, REQUEST_CHANGES or COMMENT (body needed "
         "except for APPROVE).",
         _obj({"repo": REPO, "number": NUM,
               "event": {"enum": ["APPROVE", "REQUEST_CHANGES", "COMMENT"]}, "body": _S},
              ("repo", "number", "event")),
         _pr_review, "review", "Pull requests: write", write=True),
    Tool("pr_merge", "Merge a pull request. `sha` must be the PR head you checked; GitHub "
         "refuses if the head moved. Branch protection still applies.",
         _obj({"repo": REPO, "number": NUM, "sha": SHA,
               "method": {"enum": ["merge", "squash", "rebase"]}, "commit_title": _S},
              ("repo", "number", "sha")),
         _pr_merge, "merge", "Contents: write", write=True),
    Tool("repo_create", f"Create a repository in {ORG} (private by default).",
         _obj({"name": REPO, "private": {"type": "boolean"}, "description": _S,
               "auto_init": {"type": "boolean"}}, ("name",)),
         _repo_create, "repo", "Administration: write", write=True),
    Tool("repo_delete", "Delete a repository. Works only for a repository the owner has "
         "approved by name (hub admin: `--allow-delete <repo>` in the connector command); "
         f"`confirm` must be '{ORG}/<repo>'. Ask the owner first.",
         _obj({"repo": REPO, "confirm": _S}, ("repo", "confirm")),
         _repo_delete, "deleted", "Administration: write", write=True, destructive=True),
)

ALL_TOOLS = READ_TOOLS + WRITE_TOOLS
