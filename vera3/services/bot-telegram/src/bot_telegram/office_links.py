"""Keep the same destination in Telegram HTML and its plain-text fallback."""
from vera_shared.room.office_report import task_link

from bot_telegram.message_style import link as styled_link
from bot_telegram.message_style import with_title


def numbered_message(body: str, room: str, task_id: str, number: int, original: str | None) -> tuple[str, str, str]:
    """Return Telegram HTML, fallback and the exact text seen in an HTML reply."""
    link = task_link(task_id, room)
    label = f"№{number}"
    html = f"{with_title(body)}\n\n{styled_link(label, link)}"
    plain = f"{body}\n\n{label} {link}"
    visible = f"{body}\n\n{label}"
    if original:
        html += f" · {styled_link('Исходное сообщение', original)}"
        plain += f"\nИсходное сообщение {original}"
        visible += " · Исходное сообщение"
    return html, plain, visible
