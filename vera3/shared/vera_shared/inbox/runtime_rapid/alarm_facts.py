"""От кого, о чём и суть одной строкой для сообщения владельцу.

Разрешено владельцем 29.12.2026 только для его личного Telegram: в комнату, карточки и журналы это не попадает.
Коды входа не показываются, ссылки заменяются словом, чтобы их нельзя было нажать."""
from __future__ import annotations

import re
from email.utils import parseaddr

from vera_shared.inbox.contracts import Row
from vera_shared.inbox.work_hints import signals
from vera_shared.ingest.envelope import parse_content
from vera_shared.ingest.event_text import describe, one_line, snippet_of
from vera_shared.login_codes import holds_code
from vera_shared.redact_view import redact_view

GIST_CHARS, FIELD_CHARS = 200, 150
HIDDEN = "в сообщении код или пароль, текст не показан"
_LINK = re.compile(r"(?:https?://|www\.)\S+|\b[\w-]+(?:\.[\w-]+)+/\S*", re.I)


def _plain(text: str, limit: int) -> str:
    return one_line(_LINK.sub("[ссылка]", redact_view(text)), limit)


def _sender(row: Row, headers: dict[str, str], who: str) -> str:
    meta = row.get("meta") or {}
    name, address = parseaddr(str(meta.get("from") or headers.get("From") or ""))
    if "@" in address:  # адрес виден всегда: имя подделать легко
        return f"{name} ({address})" if name and name != address else address
    who = who or str(meta.get("sender_name") or meta.get("sender_username") or "")
    chat = str(meta.get("chat_title") or "")
    return f"{who}, чат «{chat}»" if who and chat and chat.casefold() != who.casefold() else who or chat


def _gist(row: Row, text: str, body: str) -> str:
    summary = next((s["summary"] for s in signals(row) if isinstance(s.get("summary"), str) and s["summary"].strip()), "")
    if summary and not holds_code(summary):
        return summary
    return HIDDEN if holds_code(text) else snippet_of(body, GIST_CHARS)


def alarm_facts(row: Row) -> dict[str, str]:
    """Только непустые поля: sender, subject, gist."""
    parsed = parse_content(row.get("content"))
    meta = row.get("meta") or {}
    subject = str(meta.get("subject") or parsed.headers.get("Subject") or "")
    gist = _gist(row, f"{subject}\n{parsed.body}", parsed.body)
    found = {"sender": _plain(_sender(row, parsed.headers, describe(parsed, meta).who), FIELD_CHARS),
             "subject": HIDDEN if holds_code(subject) else _plain(subject, FIELD_CHARS),
             "gist": _plain(gist, GIST_CHARS)}
    if found["gist"].casefold() == found["subject"].casefold():
        del found["gist"]
    return {key: value for key, value in found.items() if value}
