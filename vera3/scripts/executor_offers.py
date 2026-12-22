"""Офер канарейки A на клиенте исполнителя (Dot room #8903, #8939): офер непрозрачен, поэтому
accept — только при свежем маяке хотя бы одной живой сессии с рабочим деревом, иначе
decline busy. Проект и заголовок приходят в ответе accept: нет живой сессии с этим
проектом — сразу fenced release в open. Иначе — передача задачи сессии и ожидание её
подхвата (rebind аренды с экземпляра клиента на экземпляр сессии, событие видно на
сервере); нет подхвата за PICKUP_TIMEOUT_S — fenced release. Наружу — только коды исходов."""
from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from executor_sessions import (
    SESSIONS_DIR,
    fresh_session_for,
    fresh_sessions,
    hand_over,
    take_task,
)
from room_mcp_client import ToolError

PICKUP_TIMEOUT_S = 60.0
PICKUP_POLL_S = 5.0
Call = Callable[[str, dict[str, Any]], dict[str, Any]]


def instance_id(handle: str) -> str:
    return handle.split("~", 1)[0]


class OfferHandler:
    def __init__(self, call: Call, *, root: Path = SESSIONS_DIR,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._call, self._root, self._clock, self._sleep = call, root, clock, sleep

    def handle(self, instance: str, offer: dict[str, Any]) -> str:
        ref = {"instance": instance, "offer_id": offer["offer_id"],
               "offer_epoch": offer["offer_epoch"]}
        if not fresh_sessions(self._root):
            self._call("office_decline", {**ref, "reason": "busy"})
            return "declined_no_session"
        try:
            got = self._call("office_accept", ref)
        except ToolError as exc:
            return "not_allowed" if "not_allowed" in str(exc) else "offer_lost"
        if got.get("ok") is False:
            return "not_allowed"
        session = fresh_session_for(got.get("project"), self._root)
        if session is None:
            self._release(instance, got, "office canary: no live session for the project")
            return "released_no_session"
        task = {"task_id": got["task_id"], "title": got.get("title"),
                "project": got.get("project"), "fencing_token": got["fencing_token"]}
        if "access_guide" in got:
            task["access_guide"] = got["access_guide"]
        hand_over(session.session, task, self._root)
        if self._picked_up(instance, got["task_id"]):
            return "picked_up"
        take_task(session.session, self._root)  # сессия не забрала — передача снимается
        self._release(instance, got, "office canary: no session pickup")
        return "released_no_pickup"

    def _release(self, instance: str, got: dict[str, Any], note: str) -> None:
        self._call("room_task_release", {"task_id": got["task_id"],
                                         "fencing_token": got["fencing_token"],
                                         "instance": instance, "status": "open",
                                         "note": note})

    def _picked_up(self, instance: str, task_id: str) -> bool:
        mine = instance_id(instance)
        deadline = self._clock() + PICKUP_TIMEOUT_S
        while True:
            events = self._call("room_task_history", {"task_id": task_id, "instance": instance}).get("events", [])
            if any(e.get("kind") == "rebind"
                   and (e.get("data") or {}).get("from_instance") == mine for e in events):
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(PICKUP_POLL_S)
