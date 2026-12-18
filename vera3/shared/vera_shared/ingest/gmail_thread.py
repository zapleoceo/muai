"""Ключи цепочки письма Gmail: threadId и заголовки Message-ID / In-Reply-To.

Один разбор для живого приёмника и для дозаполнения старых писем, чтобы
цепочка в `/context/event` собиралась по одинаковым ключам.
"""
from __future__ import annotations

from typing import Any

#: Заголовки, которые дозаполнение просит у Gmail (format=metadata).
HEADERS = ("Message-ID", "In-Reply-To")
MAX_CHARS = 300


def _clean(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:MAX_CHARS] if value else None


def thread_fields(msg: dict[str, Any]) -> dict[str, str]:
    """{thread_id, message_id, in_reply_to} из ответа messages.get; пустые опущены."""
    headers = {h.get("name", "").lower(): h.get("value")
               for h in (msg.get("payload") or {}).get("headers", [])}
    found = {"thread_id": _clean(msg.get("threadId")),
             "message_id": _clean(headers.get("message-id")),
             "in_reply_to": _clean(headers.get("in-reply-to"))}
    return {k: v for k, v in found.items() if v}
