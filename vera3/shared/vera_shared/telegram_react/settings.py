"""One switch for the whole reaction loop, and its rate limits."""
from __future__ import annotations

import os

READ_ACK_FORBIDDEN = ("send_read_acknowledge", "mark_read", "read_history")


def enabled() -> bool:
    return os.getenv("TELEGRAM_REACT_ENABLED", "0") == "1"


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def notify_per_hour() -> int:
    return _int("TELEGRAM_REACT_NOTIFY_PER_HOUR", 60)


def draft_per_hour() -> int:
    return _int("TELEGRAM_REACT_DRAFT_PER_HOUR", 20)


MIN_DIGEST_MINUTES = 15
# Reserved notify preset. No free-form instructions are executed.
URGENT_PRIVATE = "local:urgent-private-v1"
URGENT_TITLE = "Срочное личное сообщение"
QUESTION_ANSWER_TITLE = "Ответ на твой вопрос"
