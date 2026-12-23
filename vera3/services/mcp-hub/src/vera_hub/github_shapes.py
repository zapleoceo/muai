"""Что из ответа GitHub уходит агенту: белые списки полей и отметки об обрезке.

Почта, токены и служебные ссылки API наружу не идут. Обрезанное поле всегда названо в
`truncated`, у длинного текста есть `next_offset`, у списка — `has_more`.
"""
from __future__ import annotations

import base64
import binascii
from typing import Any

import httpx

from vera_hub.github_api import BAD_SHAPE, GithubFailure

MAX_TEXT = 200_000
SHORT, LISTED, FULL = 300, 4000, 70_000  # тело PR, issue и комментария в GitHub — до 65 536
MAX_ENTRIES = 1000  # больше GitHub по одной папке не отдаёт
_LONG = {"body", "patch", "commit.message", "message", "description", "diff_hunk"}

REPO_F = ("name", "full_name", "private", "visibility", "archived", "default_branch",
          "description", "html_url", "pushed_at", "updated_at", "language")
ENTRY_F = ("name", "path", "type", "size", "sha")
BRANCH_F = ("name", "commit.sha", "protected")
COMMIT_F = ("sha", "commit.message", "commit.author.name", "commit.author.date", "author.login",
            "html_url")
PR_F = ("number", "title", "state", "draft", "merged", "mergeable", "mergeable_state",
        "user.login", "head.ref", "head.sha", "base.ref", "html_url", "created_at", "updated_at",
        "merged_at", "additions", "deletions", "changed_files", "body")
PR_FILE_F = ("filename", "status", "additions", "deletions", "changes", "patch")
COMMENT_F = ("id", "user.login", "body", "created_at", "html_url")
REVIEW_F = ("id", "state", "user.login", "body", "commit_id", "submitted_at", "html_url")
LINE_F = ("id", "in_reply_to_id", "user.login", "path", "line", "side", "commit_id", "diff_hunk",
          "body", "created_at", "html_url")
ISSUE_F = ("number", "title", "state", "state_reason", "user.login", "comments", "created_at",
           "updated_at", "closed_at", "html_url", "body")
WORKFLOW_F = ("id", "name", "path", "state")
RUN_F = ("id", "name", "path", "head_branch", "head_sha", "event", "status", "conclusion",
         "run_attempt", "created_at", "html_url")
JOB_F = ("id", "name", "status", "conclusion", "started_at", "completed_at", "html_url")
STEP_F = ("number", "name", "status", "conclusion")
FILE_COMMIT_F = ("content.path", "content.sha", "commit.sha", "commit.html_url")

_ONE = {"repo": REPO_F, "pr": PR_F, "comment": COMMENT_F, "review": REVIEW_F,
        "ref": ("ref", "object.sha"), "note": ("message",)}
_MANY = {"branches": (BRANCH_F, LISTED), "commits": (COMMIT_F, LISTED), "prs": (PR_F, LISTED),
         "pr_files": (PR_FILE_F, LISTED), "comments": (COMMENT_F, FULL),
         "reviews": (REVIEW_F, FULL), "line_comments": (LINE_F, FULL)}
_NESTED = {"runs": ("workflow_runs", RUN_F), "workflows": ("workflows", WORKFLOW_F)}


def pick(obj: Any, fields: tuple[str, ...], long: int = FULL) -> dict[str, Any]:
    """Только перечисленные скалярные поля (`a.b` → ключ `a_b`); обрезанные названы в `truncated`."""
    out: dict[str, Any] = {}
    cut: list[str] = []
    if not isinstance(obj, dict):
        return out
    for name in fields:
        cur: Any = obj
        for part in name.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
        key = name.replace(".", "_")
        limit = long if name in _LONG else SHORT
        if isinstance(cur, str) and len(cur) > limit:
            cur = cur[:limit]
            cut.append(key)
        if isinstance(cur, (str, int, float, bool)):
            out[key] = cur
    if cut:
        out["truncated"] = cut
    return out


def window(text: str, offset: int, key: str) -> dict[str, Any]:
    """Часть длинного текста; остальное читается следующим вызовом с `next_offset`."""
    end = offset + MAX_TEXT
    out: dict[str, Any] = {key: text[offset:end], "truncated": end < len(text)}
    if end < len(text):
        out["next_offset"] = end
    return out


def issue_view(data: Any, long: int = FULL) -> dict[str, Any]:
    out = pick(data, ISSUE_F, long)
    labels = data.get("labels") if isinstance(data, dict) else None
    out["labels"] = [x["name"][:100] for x in (labels if isinstance(labels, list) else [])
                     if isinstance(x, dict) and isinstance(x.get("name"), str)]
    out["is_pull_request"] = isinstance(data, dict) and "pull_request" in data
    return out


def _rows(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, list):
        raise GithubFailure(BAD_SHAPE)
    return [x for x in data if isinstance(x, dict)]


def _file(data: Any, offset: int) -> dict[str, Any]:
    if isinstance(data, list):
        return {"text": None, "note": "this path is a folder; use tree_list"}
    out = pick(data, ENTRY_F)
    if data.get("type") != "file":
        return {**out, "text": None, "note": "not a file; use tree_list"}
    raw = data.get("content")
    if data.get("encoding") != "base64" or not isinstance(raw, str):
        return {**out, "text": None, "note": "file is over 1 MB: too large for this tool"}
    try:
        text = base64.b64decode(raw).decode("utf-8")
    except (binascii.Error, ValueError):
        return {**out, "text": None, "note": "binary file"}
    return {**out, **window(text, offset, "text")}


def _job(job: dict[str, Any]) -> dict[str, Any]:
    steps = job.get("steps")
    return {**pick(job, JOB_F),
            "steps": [pick(s, STEP_F) for s in (steps if isinstance(steps, list) else [])]}


def view(kind: str, reply: httpx.Response, args: dict[str, Any]) -> dict[str, Any]:
    """Ответ GitHub → ответ агенту. Неожиданная форма — ошибка, а не пустой результат."""
    offset = args.get("offset", 0)
    if kind == "diff":
        return window(reply.text, offset, "diff")
    try:
        data = reply.json() if reply.content else {}
    except ValueError:
        raise GithubFailure("GitHub answer is not JSON.") from None
    more = {"has_more": 'rel="next"' in reply.headers.get("link", "")}
    if kind in _MANY:
        fields, long = _MANY[kind]
        return {"items": [pick(x, fields, long) for x in _rows(data)], **more}
    if kind == "issues":
        rows = _rows(data)
        issues = [issue_view(x, LISTED) for x in rows if "pull_request" not in x]
        return {"items": issues, "pull_requests_skipped": len(rows) - len(issues), **more}
    if kind == "contents":
        rows = _rows(data if isinstance(data, list) else [data])
        return {"items": [pick(x, ENTRY_F) for x in rows], "truncated": len(rows) >= MAX_ENTRIES}
    if isinstance(data, list) and kind == "file":
        return _file(data, offset)
    if not isinstance(data, dict):
        raise GithubFailure(BAD_SHAPE)
    if kind == "file":
        return _file(data, offset)
    if kind == "issue":
        return issue_view(data)
    if kind == "jobs":
        return {"total": data.get("total_count"),
                "items": [_job(j) for j in _rows(data.get("jobs"))], **more}
    if kind in _NESTED:
        key, fields = _NESTED[kind]
        return {"total": data.get("total_count"),
                "items": [pick(x, fields) for x in _rows(data.get(key))], **more}
    return pick(data, _ONE[kind])
