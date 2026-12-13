"""Офер канарейки A на клиенте исполнителя (Dot room #8903): accept только при свежем
маяке живой сессии с рабочим деревом по проекту офера, иначе decline busy; после accept —
передача задачи сессии и ожидание её подхвата (rebind аренды с экземпляра клиента на
экземпляр сессии, событие видно на сервере). Нет подхвата за PICKUP_TIMEOUT_S — fenced
release задачи обратно в open. Наружу — только коды исходов."""
from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from executor_sessions import SESSIONS_DIR, fresh_session_for, hand_over, take_task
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
        session = fresh_session_for(offer.get("project"), self._root)
        if session is None:
            self._call("office_decline", {**ref, "reason": "busy"})
            return "declined_no_session"
        try:
            got = self._call("office_accept", ref)
        except ToolError as exc:
            return "not_allowed" if "not_allowed" in str(exc) else "offer_lost"
        hand_over(session.session, {"task_id": got["task_id"], "title": offer.get("title"),
                                    "project": offer.get("project"),
                                    "fencing_token": got["fencing_token"]}, self._root)
        if self._picked_up(instance, got["task_id"]):
            return "picked_up"
        take_task(session.session, self._root)  # сессия не забрала — передача снимается
        self._call("room_task_release", {"task_id": got["task_id"],
                                         "fencing_token": got["fencing_token"],
                                         "instance": instance, "status": "open",
                                         "note": "office canary: no session pickup"})
        return "released_no_pickup"

    def _picked_up(self, instance: str, task_id: str) -> bool:
        mine = instance_id(instance)
        deadline = self._clock() + PICKUP_TIMEOUT_S
        while True:
            events = self._call("room_task_history", {"task_id": task_id}).get("events", [])
            if any(e.get("kind") == "rebind"
                   and (e.get("data") or {}).get("from_instance") == mine for e in events):
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(PICKUP_POLL_S)
