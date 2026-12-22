"""Какие сообщения Room касаются этой сессии. Решение только по метаданным.

Токен общий у нескольких сессий, поэтому адреса `to` мало: важны метка сессии и карточка.
Личные уведомления не имеют рабочей карточки и отсеиваются здесь, до хода модели. Сервер не
умеет отдавать сообщения совсем без текста, поэтому запрашивается предел в один символ.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

#: Ноль означает полный текст, меньше единицы сервер не принимает.
BODY_CHARS = 1
PAGE = 200
#: Вид, которого не бывает: ответ несёт правила и курсор без единого сообщения.
NO_MESSAGES = "none"
PRIVATE_PROJECTS = frozenset({"personal", "family"})
CLOSED = frozenset({"done", "cancelled"})
#: Идентификатор попадает в задание хода, поэтому свободный текст в нём недопустим.
SAFE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")

Call = Callable[[str, dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class Signal:
    id: int
    task_id: str | None = None


def _same(left: object, right: object) -> bool:
    return isinstance(left, str) and isinstance(right, str) and left.casefold() == right.casefold()


def expects_action(message: dict[str, Any]) -> bool:
    """Ответы и подтверждения ход не запускают, иначе два слушателя будили бы друг друга."""
    if message.get("from") == "owner":
        return True
    status = message.get("status")
    return (status in ("request", "question", "blocked")
            or (status == "info" and not message.get("in_reply_to")))


class RoomView:
    """Чтение Room от имени одной сессии: свои сообщения, свои карточки, свой курсор."""

    def __init__(self, call: Call, instance: str, session: str) -> None:
        self._call, self._session = call, session
        self._instance = {"instance": instance}
        self._own = instance.partition("~")[0]
        self.consumer = "listener-" + sha256(session.casefold().encode()).hexdigest()[:16]

    def _mine(self, card: dict[str, Any]) -> bool:
        if holder := card.get("holder_instance"):
            return holder == self._own
        if card.get("lease_holder"):  # живая аренда старого клиента без instance
            return _same(card.get("holder_session"), self._session)
        return (_same(card.get("responsible"), self._session)
                or (card.get("status") in ("in_progress", "blocked")
                    and _same(card.get("holder_session"), self._session)))

    def _cards(self, **filters: Any) -> list[dict[str, Any]]:
        return self._call("room_tasks", {**self._instance, "limit": PAGE, **filters}).get("tasks") or []

    def select(self, messages: list[dict[str, Any]]) -> list[Signal]:
        asked = [message for message in messages if message.get("to") and expects_action(message)]
        cards = ({card.get("task_id"): card for card in self._cards(queue="open")}
                 if any(message.get("task_id") for message in asked) else {})
        found = []
        for message in asked:
            named, task_id = _same(message["to"], self._session), message.get("task_id")
            if not task_id:
                if named:
                    found.append(Signal(message["id"]))
                continue
            card = cards.get(task_id)
            if (card and self._work(card) and SAFE_ID.fullmatch(task_id)
                    and (named or self._mine(card))):
                found.append(Signal(message["id"], task_id))
        return found

    @staticmethod
    def _work(card: dict[str, Any]) -> bool:
        """Личная карточка и карточка без проекта слушателя не касаются."""
        project = str(card.get("project") or "").strip().casefold()
        return bool(project) and project not in PRIVATE_PROJECTS and card.get("status") not in CLOSED

    def page(self, after: int | None) -> dict[str, Any]:
        args = {**self._instance, "session": self._session, "exclude_system": True,
                "limit": PAGE, "max_body_chars": BODY_CHARS}
        return self._call("room_inbox", args if after is None else {**args, "after_id": after})

    def tail(self) -> int:
        """Последнее сообщение комнаты. С него начинает слушатель без сохранённого состояния."""
        last = self._call("room_history", {**self._instance, "limit": 1, "max_body_chars": BODY_CHARS})
        return max((message["id"] for message in last.get("messages") or []), default=0)

    def acknowledged(self) -> int:
        """Курсор этой сессии. Его двигает сам ход, когда обработал сообщения."""
        result = self._call("room_inbox", {
            **self._instance, "session": self._session, "consumer": self.consumer,
            "kind": NO_MESSAGES, "limit": 1, "max_body_chars": BODY_CHARS})
        return int(result.get("cursor") or 0)

    def trace(self) -> frozenset[tuple[Any, ...]]:
        """Отпечаток своих карточек. Изменился за ход — значит, работа в Room была."""
        return frozenset((card.get("task_id"), card.get("status"), card.get("updated_at"))
                         for card in self._cards()
                         if self._mine(card) or _same(card.get("holder_session"), self._session))
