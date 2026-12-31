"""Инструменты `vera/github`: issues — список, чтение, создание, правка, закрытие, комментарии."""
from __future__ import annotations

from typing import Any

from vera_hub.github_args import (
    NUM,
    PAGE,
    REPO,
    STR,
    Request,
    Tool,
    ToolInputError,
    choice_arg,
    given,
    int_arg,
    obj_schema,
    page_args,
    repo_url,
    text_arg,
)
from vera_hub.message_hints import GITHUB_BODY, GITHUB_REPLY

MAX_BODY_TEXT = 60_000


def _url(a: dict[str, Any]) -> str:
    return f"{repo_url(a)}/issues/{int_arg(a, 'number', 1, 10**9)}"


def _labels(a: dict[str, Any]) -> list[str] | None:
    value = a.get("labels")
    if value is None:
        return None
    if (not isinstance(value, list) or len(value) > 20
            or any(not isinstance(x, str) or not 0 < len(x) <= 50 or "," in x for x in value)):
        raise ToolInputError("labels: up to 20 names of 1..50 chars, without commas")
    return value


def _list(a: dict[str, Any]) -> Request:
    labels = _labels(a)
    return Request("GET", f"{repo_url(a)}/issues", given(
        state=choice_arg(a, "state", ("open", "closed", "all"), "open"),
        labels=",".join(labels) if labels else None, **page_args(a)))


def _create(a: dict[str, Any]) -> Request:
    return Request("POST", f"{repo_url(a)}/issues", body=given(
        title=text_arg(a, "title", 256), labels=_labels(a),
        body=text_arg(a, "body", MAX_BODY_TEXT, required=False)))


def _edit(a: dict[str, Any]) -> Request:
    body = given(
        title=text_arg(a, "title", 256) if "title" in a else None,
        body=text_arg(a, "body", MAX_BODY_TEXT, required=False), labels=_labels(a),
        state=choice_arg(a, "state", ("open", "closed")) if "state" in a else None)
    if "state_reason" in a:
        if body.get("state") != "closed":
            raise ToolInputError("state_reason: only together with state = closed")
        body["state_reason"] = choice_arg(a, "state_reason", ("completed", "not_planned"))
    if not body:
        raise ToolInputError("nothing to change: pass title, body, labels or state")
    return Request("PATCH", _url(a), body=body)


_ONE = {"repo": REPO, "number": NUM}
_KEY = ("repo", "number")
_LABELS = {"type": "array", "items": STR, "maxItems": 20}
_READ, _WRITE = "Issues: read", "Issues: write"
TOOLS = (
    Tool("issues_list", "Issues (open by default). GitHub mixes pull requests into this list; "
         "they are left out and counted. Long texts are cut: see issue_get.",
         obj_schema({"repo": REPO, "state": {"enum": ["open", "closed", "all"]},
                     "labels": _LABELS, **PAGE}, ("repo",)), _READ, build=_list, view="issues"),
    Tool("issue_get", "One issue with its full text and labels.", obj_schema(_ONE, _KEY), _READ,
         build=lambda a: Request("GET", _url(a)), view="issue"),
    Tool("issue_comments", "Comments of an issue.", obj_schema({**_ONE, **PAGE}, _KEY), _READ,
         build=lambda a: Request("GET", f"{_url(a)}/comments", page_args(a)), view="comments"),
    Tool("issue_create", "Open an issue.",
         obj_schema({"repo": REPO, "title": STR, "body": GITHUB_BODY, "labels": _LABELS},
                    ("repo", "title")), _WRITE, build=_create, view="issue", write=True),
    Tool("issue_edit", "Change title, body or labels (the new list replaces the old one); state "
         "closes or reopens the issue.",
         obj_schema({**_ONE, "title": STR, "body": GITHUB_BODY, "labels": _LABELS,
                     "state": {"enum": ["open", "closed"]},
                     "state_reason": {"enum": ["completed", "not_planned"]}}, _KEY), _WRITE,
         build=_edit, view="issue", write=True),
    Tool("issue_comment", "Add a comment to an issue.",
         obj_schema({**_ONE, "body": GITHUB_REPLY}, (*_KEY, "body")), _WRITE,
         build=lambda a: Request("POST", f"{_url(a)}/comments",
                                 body={"body": text_arg(a, "body", MAX_BODY_TEXT)}),
         view="comment", write=True),
)
