"""One switch for the whole reaction loop, and its rate limits."""
from __future__ import annotations

from vera_shared import flags

READ_ACK_FORBIDDEN = ("send_read_acknowledge", "mark_read", "read_history")


def enabled() -> bool:
    return flags.on("TELEGRAM_REACT_ENABLED")


def notify_per_hour() -> int:
    return int(flags.number("TELEGRAM_REACT_NOTIFY_PER_HOUR"))


def draft_per_hour() -> int:
    return int(flags.number("TELEGRAM_REACT_DRAFT_PER_HOUR"))


MIN_DIGEST_MINUTES = 15
# Reserved notify preset. No free-form instructions are executed.
URGENT_PRIVATE = "local:urgent-private-v1"
URGENT_TITLE = "Срочное личное сообщение"
QUESTION_ANSWER_TITLE = "Ответ на твой вопрос"
