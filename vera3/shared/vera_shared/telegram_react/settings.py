"""One switch for the whole reaction loop, and its rate limits."""
from __future__ import annotations

import os

from vera_shared.ingest.envelope import message_body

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
_DEFAULT_BOT = "Dimondra_Ai_Bot"


def vera_bot(meta: dict) -> bool:
    names = [os.getenv("TELEGRAM_BOT_USERNAME", _DEFAULT_BOT), _DEFAULT_BOT,
             *os.getenv("OWN_BOT_USERNAMES", "").split(",")]
    ids = [os.getenv("TELEGRAM_BOT_TOKEN", "").split(":", 1)[0],
           *os.getenv("OWN_BOT_IDS", "").split(",")]
    name = str(meta.get("sender_username") or "").strip().lstrip("@").casefold()
    return (bool(name) and name in {entry.strip().lstrip("@").casefold() for entry in names}
            or str(meta.get("sender_id")) in {entry.strip() for entry in ids if entry.strip().isdecimal()})


def own_reaction_notice(meta: dict, content: str | None) -> bool:
    """The Vera bot's notices for the owner can arrive again through the userbot."""
    heading = message_body(content).partition("\n")[0].strip()
    return heading in (URGENT_TITLE, QUESTION_ANSWER_TITLE) and vera_bot(meta)
