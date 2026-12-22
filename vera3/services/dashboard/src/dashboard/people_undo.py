"""Разрешение на «Вернуть» выдаётся только ответом на правку людей."""
from __future__ import annotations

import time
from typing import TypeVar

from fastapi import Request, Response

from dashboard.auth import read_signed, sign

GRAPH_UNDO = "/api/graph/undo"
CONSOLE_UNDO = "/console/api/vera/people/undo"
_COOKIE = "people_edit"
_WINDOW = 300
_Response = TypeVar("_Response", bound=Response)


def _edit_key(path: str, ids: list[int]) -> str:
    return f"people:{path}:" + "-".join(map(str, ids))


def remember_edit(response: _Response, ids: list[int], path: str) -> _Response:
    """Одинаковый набор записей для всей правки, даже если связей несколько."""
    if ids:
        token = sign(f"{_edit_key(path, ids)}:{int(time.time())}")
        response.set_cookie(_COOKIE, token, max_age=_WINDOW, httponly=True,
                            secure=True, samesite="strict", path=path)
    return response


def matches_edit(request: Request, ids: list[int], path: str) -> bool:
    payload = read_signed(request.cookies.get(_COOKIE)) or ""
    key, _, issued = payload.rpartition(":")
    return key == _edit_key(path, ids) and issued.isdigit() and 0 <= time.time() - int(issued) < _WINDOW


def forget_edit(response: Response, path: str) -> None:
    response.delete_cookie(_COOKIE, path=path, secure=True, httponly=True, samesite="strict")
