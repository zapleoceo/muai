"""Инструменты `vera/github`: ветки и коммиты.

В основную ветку коннектор не пишет: правка идёт в свою ветку и дальше через PR. Файлы
`.github/workflows/` не трогает — для них нужно отдельное право токена, которого у него нет.
"""
from __future__ import annotations

import base64
from typing import Any
from urllib.parse import quote

from vera_hub.github_api import GithubApi, GithubFailure
from vera_hub.github_args import (
    MAX_WRITE,
    REPO,
    SHA,
    STR,
    Request,
    Tool,
    ToolInputError,
    ToolRefused,
    branch_arg,
    obj_schema,
    path_arg,
    repo_url,
    sha_arg,
    text_arg,
)
from vera_hub.github_shapes import FILE_COMMIT_F, pick

MAX_FILES = 100
_MODES = ("100644", "100755")


async def off_default(api: GithubApi, a: dict[str, Any], action: str) -> str:
    """Имя ветки, если она не основная. Основная неизвестна — отказ."""
    branch = branch_arg(a)
    main = pick(await api.json(Request("GET", repo_url(a))), ("default_branch",)).get("default_branch")
    if not main:
        raise GithubFailure("GitHub did not name the default branch; nothing was changed.")
    if branch.lower() == main.lower():
        raise ToolRefused(f"'{main}' is the default branch: {action} is not allowed there. Create "
                          "a branch with branch_create and open a pull request with pr_create.")
    return branch


def _write_path(a: dict[str, Any]) -> str:
    path = path_arg(a)
    if path.lower().split("/")[:2] == [".github", "workflows"]:
        raise ToolRefused("Files in .github/workflows are out of reach of this connector: the "
                          "token has no Workflows right. Ask the owner.")
    return path


def _content(a: dict[str, Any]) -> str:
    content = a.get("content")
    if not isinstance(content, str) or len(content.encode()) > MAX_WRITE:
        raise ToolInputError(f"content: UTF-8 text up to {MAX_WRITE} bytes")
    return content


async def _branch_create(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    body = {"ref": f"refs/heads/{branch_arg(a)}", "sha": sha_arg(a, "from_sha")}
    made = await api.json(Request("POST", f"{repo_url(a)}/git/refs", body=body))
    return pick(made, ("ref", "object.sha"))


async def _head(api: GithubApi, base: str, branch: str) -> str:
    ref = await api.json(Request("GET", f"{base}/git/ref/heads/{quote(branch, safe='/')}"))
    head = pick(ref, ("object.sha",)).get("object_sha")
    if not head:
        raise GithubFailure("GitHub did not name the head of the branch; nothing was changed.")
    return head


async def _branch_delete(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    base = repo_url(a)
    branch = await off_default(api, a, "deleting")
    head = await _head(api, base, branch)
    await api.send(Request("DELETE", f"{base}/git/refs/heads/{quote(branch, safe='/')}"))
    return {"deleted_branch": branch, "head_sha": head,
            "note": "to restore it: branch_create with from_sha = head_sha"}


async def _file_put(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    path = _write_path(a)
    body = {"message": text_arg(a, "message", 2000), "branch": branch_arg(a),
            "content": base64.b64encode(_content(a).encode()).decode()}
    if (sha := sha_arg(a, required=False)) is not None:
        body["sha"] = sha
    return await _file_commit(api, a, "PUT", path, body)


async def _file_delete(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    path = _write_path(a)
    body = {"message": text_arg(a, "message", 2000), "branch": branch_arg(a), "sha": sha_arg(a)}
    return await _file_commit(api, a, "DELETE", path, body)


async def _file_commit(api: GithubApi, a: dict[str, Any], method: str, path: str,
                       body: dict[str, Any]) -> dict[str, Any]:
    await off_default(api, a, "a direct commit")
    url = f"{repo_url(a)}/contents/{quote(path, safe='/')}"
    return pick(await api.json(Request(method, url, body=body)), FILE_COMMIT_F)


def _changes(a: dict[str, Any]) -> dict[str, str | None]:
    """Путь → новый текст или None (удалить)."""
    files = a.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        raise ToolInputError(f"files: list of 1..{MAX_FILES} changes")
    out: dict[str, str | None] = {}
    for item in files:
        if not isinstance(item, dict) or set(item) - {"path", "content", "delete"}:
            raise ToolInputError("files: each item is {path, content} or {path, delete: true}")
        path = _write_path(item)
        if path in out:
            raise ToolInputError(f"files: {path} is listed twice")
        if "delete" in item and (item["delete"] is not True or "content" in item):
            raise ToolInputError(f"files: {path}: either content or delete: true")
        out[path] = None if "delete" in item else _content(item)
    if sum(len(text.encode()) for text in out.values() if text) > MAX_WRITE:
        raise ToolInputError(f"files: up to {MAX_WRITE} bytes of text in one commit")
    return out


async def _tree_modes(api: GithubApi, base: str, tree: str) -> dict[str, str]:
    data = await api.json(Request("GET", f"{base}/git/trees/{tree}", {"recursive": "1"}))
    rows = data.get("tree") if isinstance(data, dict) else None
    if not isinstance(rows, list) or data.get("truncated"):
        raise GithubFailure("The repository tree is too large for one commit; use file_put.")
    return {r["path"]: str(r.get("mode")) for r in rows if isinstance(r, dict) and "path" in r}


def _entries(changes: dict[str, str | None], modes: dict[str, str]) -> list[dict[str, Any]]:
    """Записи дерева: режим файла сохраняется, иначе скрипт потерял бы право на запуск."""
    out: list[dict[str, Any]] = []
    for path, text in changes.items():
        mode = modes.get(path)
        if mode is None and text is None:
            raise ToolRefused(f"{path}: no such file on the branch, nothing to delete.")
        if mode is not None and mode not in _MODES:
            raise ToolRefused(f"{path}: a folder, link or submodule, not a plain file.")
        entry: dict[str, Any] = {"path": path, "mode": mode or _MODES[0], "type": "blob"}
        out.append({**entry, "sha": None} if text is None else {**entry, "content": text})
    return out


async def _commit_files(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    base, changes = repo_url(a), _changes(a)
    message, parent = text_arg(a, "message", 2000), sha_arg(a, "head_sha")
    branch = await off_default(api, a, "a direct commit")
    head = await _head(api, base, branch)
    if head != parent:
        raise ToolRefused("The branch has moved: read it again before committing.", head_sha=head)
    commit = await api.json(Request("GET", f"{base}/git/commits/{head}"))
    old = str(pick(commit, ("tree.sha",)).get("tree_sha"))
    entries = _entries(changes, await _tree_modes(api, base, old))
    tree = await api.json(Request("POST", f"{base}/git/trees",
                                  body={"base_tree": old, "tree": entries}))
    new = pick(tree, ("sha",)).get("sha")
    if new == old:
        raise ToolRefused("The files already have this content: nothing to commit.")
    made = pick(await api.json(Request("POST", f"{base}/git/commits", body={
        "message": message, "tree": new, "parents": [head]})), ("sha", "html_url"))
    # force=false: чужой коммит, пришедший между шагами, GitHub затереть не даст
    await api.json(Request("PATCH", f"{base}/git/refs/heads/{quote(branch, safe='/')}",
                           body={"sha": made.get("sha"), "force": False}))
    return {"branch": branch, "commit_sha": made.get("sha"), "html_url": made.get("html_url"),
            "files": len(entries)}


_RIGHT = "Contents: write"
_NOT_MAIN = " Not on the default branch and not in .github/workflows."
_FILES = {"type": "array", "minItems": 1, "maxItems": MAX_FILES, "items": {
    "type": "object", "required": ["path"], "additionalProperties": False,
    "properties": {"path": STR, "content": STR, "delete": {"const": True}}}}
TOOLS = (
    Tool("branch_create", "Create a branch from a commit sha.",
         obj_schema({"repo": REPO, "branch": STR, "from_sha": SHA}, ("repo", "branch", "from_sha")),
         _RIGHT, run=_branch_create, write=True),
    Tool("branch_delete", "Delete a branch, never the default one. Returns its head sha, so the "
         "branch can be restored.",
         obj_schema({"repo": REPO, "branch": STR}, ("repo", "branch")), _RIGHT,
         run=_branch_delete, write=True, destructive=True),
    Tool("file_put", "Commit one text file to a branch (create, or update with its current blob "
         "sha from file_read)." + _NOT_MAIN,
         obj_schema({"repo": REPO, "path": STR, "branch": STR, "message": STR, "content": STR,
                     "sha": SHA}, ("repo", "path", "branch", "message", "content")), _RIGHT,
         run=_file_put, write=True, destructive=True),
    Tool("file_delete", "Commit removal of one file from a branch (needs its blob sha)." + _NOT_MAIN,
         obj_schema({"repo": REPO, "path": STR, "branch": STR, "message": STR, "sha": SHA},
                    ("repo", "path", "branch", "message", "sha")), _RIGHT,
         run=_file_delete, write=True, destructive=True),
    Tool("commit_files", "Commit several text files at once: {path, content} writes the whole "
         "file, {path, delete: true} removes it. head_sha is the branch head you read; if the "
         "branch moved, nothing is written." + _NOT_MAIN,
         obj_schema({"repo": REPO, "branch": STR, "message": STR, "head_sha": SHA, "files": _FILES},
                    ("repo", "branch", "message", "head_sha", "files")), _RIGHT,
         run=_commit_files, write=True, destructive=True),
)
