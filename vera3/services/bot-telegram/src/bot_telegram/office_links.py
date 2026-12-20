"""Keep the same destination in Telegram HTML and its plain-text fallback."""
from html import escape

from vera_shared.room.office_report import task_link


def numbered_message(body: str, room: str, task_id: str, number: int, original: str | None) -> tuple[str, str, str]:
    """Return Telegram HTML, fallback and the exact text seen in an HTML reply."""
    link = task_link(task_id, room)
    label = f"№{number}"
    html = f'{escape(body, quote=False)}\n\n<a href="{escape(link)}">{label}</a>'
    plain = f"{body}\n\n{label} {link}"
    visible = f"{body}\n\n{label}"
    if original:
        html += f' · <a href="{escape(original)}">Исходное сообщение</a>'
        plain += f"\nИсходное сообщение {original}"
        visible += " · Исходное сообщение"
    return html, plain, visible
