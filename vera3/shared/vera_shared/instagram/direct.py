"""Входящие Direct → события. Одно чтение списка диалогов: оно не отмечает сообщения прочитанными."""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from vera_shared.ingest import insert_events, sync_author_entities
from vera_shared.instagram import service

log = logging.getLogger(__name__)

#: При первом включении и после перерыва старая переписка не загружается.
HISTORY = timedelta(days=7)
THREADS = 20
PER_THREAD = 20
#: Длиннее подпись пересланного поста не хранится.
CAPTION = 500


class DirectError(Exception):
    """Instagram не отдал диалоги; `state` — состояние входа."""

    def __init__(self, state: str) -> None:
        super().__init__(state)
        self.state = state


def _body(message: dict, kind: str) -> str:
    """Текст отправителя, а подпись пересланного поста отдельно: просьбы в ней обращены не к владельцу."""
    text = (message.get("text") or "").strip()
    share = message.get("share") or {}
    about = [
        f"Автор публикации: {share['author']}" if share.get("author") else "",
        f"Подпись публикации: {' '.join(share['title'].split())[:CAPTION]}" if share.get("title") else "",
        share.get("url") or "",
    ]
    if any(about):
        about.insert(0, f"[Instagram: {kind}, пересланная публикация, не слова отправителя]")
    return "\n".join(line for line in (text, *about) if line) or f"[Instagram: {kind}]"


def _event(thread: dict, message: dict, owner: str, at: datetime) -> dict[str, Any]:
    names = {u["pk"]: u["username"] for u in thread["users"] if u.get("username")}
    sender = message.get("user_id")
    # Неизвестный отправитель не приписывается владельцу.
    role = "unknown" if not sender else "self" if sender == owner else "counterparty"
    direction = {"self": "sent", "counterparty": "received"}.get(role, "unknown")
    name = names.get(sender)
    label = "Я" if role == "self" else f"@{name}" if name else "Неизвестный автор"
    chat = ", ".join(names.values()) or thread.get("thread_title") or "Без названия"
    kind = message.get("item_type") or "message"
    return {
        "source": "instagram",
        "source_event_id": f"ig:{thread['id']}:{message['id']}",  # тот же ключ, что у событий до 2026-12-25
        "account": owner,
        "category": "group" if thread.get("is_group") else "user",
        "content_text": f"Author: {label} [{role}]\nChat: {chat}\nDate: {at.isoformat()}\n"
                        f"Direction: {direction}\n---\n{_body(message, kind)}",
        "occurred_at": at,
        "metadata_": {
            "thread_id": thread["id"], "thread_title": chat, "is_group": bool(thread.get("is_group")),
            "message_id": message["id"], "item_type": kind, "sender_id": sender, "sender_username": name,
            "direction": direction, "author_role": role, "author_label": label,
        },
    }


def to_events(inbox: dict, now: datetime) -> list[dict[str, Any]]:
    """Сообщения не старше `HISTORY`, от старых к новым. `now` — UTC без зоны."""
    found = []
    for thread in inbox["threads"]:
        for message in thread["messages"]:
            at = datetime.fromtimestamp(message["at"], UTC).replace(tzinfo=None)
            if at >= now - HISTORY:
                found.append(_event(thread, message, inbox["owner_id"], at))
    return sorted(found, key=lambda event: event["occurred_at"])


def author_of(event: dict[str, Any]) -> dict[str, Any] | None:
    meta = event["metadata_"]
    if meta["author_role"] != "counterparty" or not meta["sender_username"]:
        return None
    name = meta["sender_username"]
    return {"identifier": f"user:{meta['sender_id']}", "name": name, "display_name": name,
            "attributes": {"username": name, "ig_user_id": meta["sender_id"]}}


async def collect(now: datetime) -> int:
    """Записать новые сообщения. → сколько добавлено; повторы пропускает ключ события."""
    inbox = await service.run("inbox", {"amount": THREADS, "per_thread": PER_THREAD})
    if "error" in inbox:
        raise DirectError(str(inbox.get("state") or "error"))
    fresh = await insert_events(to_events(inbox, now))
    await sync_author_entities(fresh, source="instagram", author_of=author_of)
    return len(fresh)
