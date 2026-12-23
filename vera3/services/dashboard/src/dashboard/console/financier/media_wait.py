"""A staff photo or a voice message nobody has read yet. It waits for recognition, and the owner is not asked.

Every state is a decision of the saved review, so it can be counted. A change of the state is a new input.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from vera_shared.inbox import business
from vera_shared.media_policy import RECOGNIZED_MEDIA_KINDS

READ = "read"
WAITING = "waiting_recognition"
UNREAD = "unread_media"
REASONS = {WAITING: "Ждёт распознавания", UNREAD: "Не распознано, вопрос не задан"}
WAIT = timedelta(days=7)  # the queue repeats failed photos, after this the message counts as unread


def state(message: dict[str, Any], now: datetime) -> str:
    if not business.not_recognized(message):
        return READ
    meta = message.get("meta") or {}
    kind, status = meta.get("media_kind"), str(meta.get("media_recognition") or "")
    final = (str(meta.get("media_permanent")).lower() == "true" or bool(meta.get("media_skip_reason"))
             or status.startswith("ok") or bool(kind) and kind not in RECOGNIZED_MEDIA_KINDS)
    return UNREAD if final or now - message["at"] > WAIT else WAITING
