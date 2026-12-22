"""Какие сообщения Room касаются этой сессии. Решение только по метаданным.

Токен общий у нескольких сессий, поэтому адреса `to` мало: важны метка сессии и карточка.
Личные уведомления не имеют рабочей карточки и отсеиваются здесь, до хода модели. Сервер не
умеет отдавать сообщения совсем без текста, поэтому запрашивается предел в один символ.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from room_registration import InstanceReplaced, RegistrationError

#: Ноль означает полный текст, меньше единицы сервер не принимает.
BODY_CHARS = 1
PAGE = 200
#: Вид, которого не бывает: ответ несёт правила и курсор без единого сообщения.
NO_MESSAGES = "none"
PRIVATE_PROJECTS = frozenset({"personal", "family"})
CLOSED = frozenset({"done", "cancelled"})
#: Идентификатор попадает в задание хода, поэтому свободный текст в нём недопустим.
SAFE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
#: Так сервер называет сообщение с предложением передать карточку (room/handoff.py).
OFFER_ID = re.compile(r"handoff-[0-9a-f]{1,64}")
#: Обход списка карточек начинается заново, если его меняли на ходу.
SCAN_TRIES = 3

log = logging.getLogger("room_supervisor")

Call = Callable[[str, dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class Signal:
    """task_id пуст и тогда, когда идентификатор карточки небезопасно вставлять в задание."""

    id: int
    task_id: str | None = None
    offer_id: str | None = None
    sender: str | None = None


def _same(left: object, right: object) -> bool:
    return isinstance(left, str) and isinstance(right, str) and left.casefold() == right.casefold()


def expects_action(message: dict[str, Any]) -> bool:
    """Ответы и подтверждения ход не запускают, иначе два слушателя будили бы друг друга."""
    # task-a-: ответ на вопрос карточки, от владельца, PM или агента.
    if message.get("from") == "owner" or str(message.get("message_id") or "").startswith("task-a-"):
        return True
    status = message.get("status")
    return (status in ("request", "question", "blocked")
            or (status == "info" and not message.get("in_reply_to")))


def _offer(message: dict[str, Any], card: dict[str, Any]) -> str | None:
    """Предложение ещё действует и адресовано получателю этого сообщения."""
    ident = message.get("message_id")
    if (isinstance(ident, str) and OFFER_ID.fullmatch(ident)
            and _same(card.get("pending_handoff_to"), message.get("to"))):
        return ident
    return None


class RoomView:
    """Чтение Room от имени одной сессии: свои сообщения, свои карточки, свой курсор."""

    def __init__(self, call: Call, instance: str, session: str) -> None:
        self._call, self._session = call, session
        self._instance = {"instance": instance}
        self._own = instance.partition("~")[0]
        self._base = "listener-" + sha256(session.casefold().encode()).hexdigest()[:16]
        self._generation = 0

    @property
    def consumer(self) -> str:
        return self._name(self._generation)

    @property
    def probe_consumer(self) -> str:
        return f"{self._base}-probe"

    def _name(self, generation: int) -> str:
        return f"{self._base}-{generation}" if generation else self._base

    def _held(self, card: dict[str, Any]) -> bool:
        """Карточку держит или последней держала эта сессия. Одно лишь назначение сюда не входит."""
        if holder := card.get("holder_instance"):
            return holder == self._own
        return _same(card.get("holder_session"), self._session)

    def _mine(self, card: dict[str, Any]) -> bool:
        if card.get("holder_instance") or card.get("lease_holder"):
            return self._held(card)  # живая аренда, в том числе старого клиента без instance
        return (_same(card.get("responsible"), self._session)
                or (card.get("status") in ("in_progress", "blocked") and self._held(card)))

    def _cards(self, **filters: Any) -> list[dict[str, Any]]:
        return self._call("room_tasks", {**self._instance, "limit": PAGE, **filters}).get("tasks") or []

    def _find(self, wanted: set[Any]) -> dict[Any, dict[str, Any]]:
        """room_tasks отдаёт только 200 последних карточек. Остальное ищет полный обход."""
        if not wanted:
            return {}
        recent = self._cards(queue="open")
        found = {card["task_id"]: card for card in recent if card.get("task_id") in wanted}
        if len(recent) >= PAGE and (missing := wanted - found.keys()):
            found.update(self._scan(missing))
        return found

    def _scan(self, wanted: set[Any]) -> dict[Any, dict[str, Any]]:
        for _ in range(SCAN_TRIES):
            found: dict[Any, dict[str, Any]] = {}
            cursor = None
            while True:
                args = {**self._instance, "limit": PAGE}
                page = self._call("room_task_inventory",
                                  {**args, "cursor": cursor} if cursor else args)
                found.update({card["task_id"]: card for card in page.get("tasks") or []
                              if card.get("task_id") in wanted})
                if page.get("complete") or wanted <= found.keys():
                    return found
                cursor = page.get("next_cursor")
                if page.get("inconsistent") or not cursor:
                    break
        # Пропустить сообщение молча нельзя: позиция остаётся, следующий запуск прочтёт его снова.
        raise RegistrationError("the card list keeps changing")

    def select(self, messages: list[dict[str, Any]]) -> list[Signal]:
        asked = [message for message in messages if message.get("to") and expects_action(message)]
        cards = self._find({message["task_id"] for message in asked if message.get("task_id")})
        found = []
        for message in asked:
            named, task_id = _same(message["to"], self._session), message.get("task_id")
            sender = message.get("from")
            if not task_id:
                if named:
                    found.append(Signal(message["id"], sender=sender))
                continue
            card = cards.get(task_id)
            if card is None or not self._work(card):
                continue
            offer = _offer(message, card)
            if named or offer or self._mine(card):
                safe = SAFE_ID.fullmatch(task_id) is not None
                found.append(Signal(message["id"], task_id if safe else None,
                                    offer if safe else None, sender))
        return found

    @staticmethod
    def _work(card: dict[str, Any]) -> bool:
        """Личная карточка слушателя не касается. Карточка без проекта личной не считается."""
        project = str(card.get("project") or "").strip().casefold()
        return project not in PRIVATE_PROJECTS and card.get("status") not in CLOSED

    def page(self, after: int | None) -> dict[str, Any]:
        args = {**self._instance, "session": self._session, "exclude_system": True,
                "limit": PAGE, "max_body_chars": BODY_CHARS}
        return self._call("room_inbox", args if after is None else {**args, "after_id": after})

    def tail(self) -> int:
        """Последнее сообщение комнаты. С него начинает слушатель при самом первом запуске."""
        last = self._call("room_history", {**self._instance, "limit": 1, "max_body_chars": BODY_CHARS})
        return max((message["id"] for message in last.get("messages") or []), default=0)

    def _cursor(self, consumer: str) -> int:
        result = self._call("room_inbox", {
            **self._instance, "session": self._session, "consumer": consumer,
            "kind": NO_MESSAGES, "limit": 1, "max_body_chars": BODY_CHARS})
        return int(result.get("cursor") or 0)

    def acknowledged(self) -> int:
        """Курсор этой сессии. Его двигает сам ход, когда обработал сообщения."""
        return self._cursor(self.consumer)

    def recover(self) -> int:
        """Найти действующий курсор на сервере. Ноль: эта метка ещё ничего не подтверждала."""
        cursor = self.acknowledged()
        while later := self._cursor(self._name(self._generation + 1)):
            self._generation += 1
            cursor = later
        return cursor

    def seed(self, ident: int) -> None:
        """Записать точку отсчёта на сервер: по ней слушатель переживёт потерю своего файла."""
        if ident > 0:
            self._call("room_ack", {"up_to_id": ident, "consumer": self.consumer})

    def prepare(self, first: int, last: int) -> None:
        """Ушедший вперёд курсор ничего не докажет, а назад он не двигается: заводим новый."""
        if self.acknowledged() >= last:
            self._generation += 1
            self.seed(first - 1)

    def probe_target(self, ident: int) -> int:
        return max(ident, self.probed() + 1)

    def probed(self) -> int:
        return self._cursor(self.probe_consumer)

    def _post(self, message_id: str, body: str, **where: Any) -> None:
        self._call("room_post", {**self._instance, "session": self._session, "status": "info",
                                 "message_id": message_id, "body": body, **where})

    def report_skip(self, item: Signal) -> None:
        """Сказать отправителю, что сообщение не обработано. Без этого пропускать его нельзя."""
        body = (f"Отчёт: слушатель {self._session} не обработал сообщение №{item.id}. Несколько "
                "запусков подряд завершились без подтверждения, хотя сам CLI работает. "
                "Повторов больше не будет. Для новой попытки нужно новое сообщение.")
        name = f"{self.consumer}-skip-{item.id}"
        where = {"to": item.sender} if item.sender else {}
        card = {"task_id": item.task_id} if item.task_id else {}
        try:
            self._post(name, body, in_reply_to=item.id, **where, **card)
        except InstanceReplaced:
            raise
        except RegistrationError:
            # Некоторые карточки не принимают обычных сообщений. Тогда отчёт идёт без карточки.
            self._post(name, body, in_reply_to=item.id, **where)

    def announce(self, kind: str, key: str, text: str) -> None:
        """Объявление без адреса: ничей ход оно не запускает. Повтор с тем же ключом не пишется."""
        try:
            self._post(f"{self._base}-{kind}-{key}", f"Отчёт: слушатель {self._session}: {text}")
        except InstanceReplaced:
            raise
        except RegistrationError:
            log.warning("the Room did not accept the notice about %s", kind)

    def trace(self) -> frozenset[tuple[Any, ...]]:
        """Отпечаток карточек, которые держит сессия. Нужен только для частоты ходов по подсказке."""
        return frozenset((card.get("task_id"), card.get("status"), card.get("updated_at"))
                         for card in self._cards() if self._held(card))
