"""One switch for the whole reaction loop, one for sending text to a model, and limits."""
from __future__ import annotations

import os

READ_ACK_FORBIDDEN = ("send_read_acknowledge", "mark_read", "read_history")


def enabled() -> bool:
    return os.getenv("TELEGRAM_REACT_ENABLED", "0") == "1"


def llm_enabled() -> bool:
    """Incoming text goes to a model only with this on and allow_llm on the rule."""
    return os.getenv("TELEGRAM_REACT_LLM_ENABLED", "0") == "1"


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def notify_per_hour() -> int:
    return _int("TELEGRAM_REACT_NOTIFY_PER_HOUR", 60)


def draft_per_hour() -> int:
    return _int("TELEGRAM_REACT_DRAFT_PER_HOUR", 20)


MIN_DIGEST_MINUTES = 15
