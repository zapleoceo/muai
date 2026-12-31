"""Keep the same destination in Telegram HTML and its plain-text fallback."""
from __future__ import annotations

from html import escape

from vera_shared.room.office_report import result_parts, task_link
from vera_shared.voice_help.chat_echo import visible_text

from bot_telegram.message_style import link as styled_link
from bot_telegram.message_style import owner_html, with_title


def question_html(body: str) -> str:
    title, _, prompt = body.partition("\n")
    return f"<b>{owner_html(title, 'question')}</b>\n{owner_html(prompt, 'question')}"


def incoming_message(channel: str, prompt: str, ident: int, source: str | None) -> tuple[str, str, str]:
    """Keep the previous plain fallback and the ID needed to recover a reply to either version."""
    title = "Письмо в Gmail" if channel == "Gmail" else "Сообщение в Telegram"
    title = title if source else "Сообщение в Пульте"
    destination = source or f"https://my.zapleo.com/#event:{ident}"
    inbox = f"https://my.zapleo.com/#inbox:{ident}"
    end = "\nОтветьте на это сообщение."
    body = f"{channel}\n{prompt}"
    plain = f"{body}\n\n{title} — {destination}\nВопрос в Пульте — {inbox}{end}"
    html = (f"{question_html(body)}\n\n{styled_link(title, destination)}\n"
            f"{styled_link(f'Вопрос в Пульте №{ident}', inbox)}{end}")
    return html, plain, visible_text(html)


def result_body(body: str) -> tuple[str, str]:
    """Only authored results carry links. Never interpret submitted HTML as Telegram markup."""
    parts = result_parts(body)
    if len(parts) == 1:
        return with_title(body), body
    html = "".join(styled_link(words, url) if url else escape(words, quote=False) for words, url in parts)
    return html, "".join(words for words, _ in parts)


def numbered_message(body: str, room: str, task_id: str, number: int | None, original: str | None, *,
                     authored: bool = False, question: bool = False) -> tuple[str, str, str]:
    """Return Telegram HTML, fallback and the exact text seen in an HTML reply."""
    link = task_link(task_id, room)
    label = f"№{number}" if number else "Карточка Офиса"
    if question:
        formatted = question_html(body)
    else:
        formatted, body = result_body(body) if authored else (with_title(body), body)
    html = f"{formatted}\n\n{styled_link(label, link)}"
    plain = f"{body}\n\n{label} {link}" if number else f"{body}\n\n{link}"
    visible = f"{visible_text(formatted)}\n\n{label}"
    if original:
        html += f" · {styled_link('Исходное сообщение', original)}"
        plain += f"\nИсходное сообщение {original}"
        visible += " · Исходное сообщение"
    return html, plain, visible
