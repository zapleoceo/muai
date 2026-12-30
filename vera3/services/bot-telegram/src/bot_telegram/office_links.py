"""Keep the same destination in Telegram HTML and its plain-text fallback."""
from __future__ import annotations

from html import escape

from vera_shared.room.office_report import result_parts, task_link

from bot_telegram.message_style import link as styled_link
from bot_telegram.message_style import with_title


def result_body(body: str) -> tuple[str, str]:
    """Only authored results carry links. Never interpret submitted HTML as Telegram markup."""
    parts = result_parts(body)
    if len(parts) == 1:
        return with_title(body), body
    html = "".join(styled_link(words, url) if url else escape(words, quote=False) for words, url in parts)
    return html, "".join(words for words, _ in parts)


def numbered_message(body: str, room: str, task_id: str, number: int, original: str | None, *,
                     authored: bool = False) -> tuple[str, str, str]:
    """Return Telegram HTML, fallback and the exact text seen in an HTML reply."""
    link = task_link(task_id, room)
    label = f"№{number}"
    formatted, body = result_body(body) if authored else (with_title(body), body)
    html = f"{formatted}\n\n{styled_link(label, link)}"
    plain = f"{body}\n\n{label} {link}"
    visible = f"{body}\n\n{label}"
    if original:
        html += f" · {styled_link('Исходное сообщение', original)}"
        plain += f"\nИсходное сообщение {original}"
        visible += " · Исходное сообщение"
    return html, plain, visible
