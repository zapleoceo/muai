"""One look for what Vera's bot writes to its owner: title, fields, quote, note.

Pure functions, no aiogram. Someone else's text always goes into a quote, times are the owner's.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from html import escape

from vera_shared import outgoing_editor
from vera_shared.telegram_text import MAX_UNITS, clip, text_runs, utf16_len
from vera_shared.timeutil import owner_local

TITLE_UNITS = 200
FIELD_UNITS = 200
Field = tuple[str, object]


@dataclass(frozen=True)
class Quote:
    text: str
    label: str = ""


def clock(at: datetime) -> str:
    return owner_local(at).strftime("%H:%M")


def moment(at: datetime) -> str:
    return owner_local(at).strftime("%d.%m %H:%M")


def link(label: str, url: str) -> str:
    return f'<a href="{escape(url)}">{escape(label, quote=False)}</a>'


def owner_html(text: str, purpose: str = "notification", *, limit: int = MAX_UNITS) -> str:
    """Render prose, never raw HTML from a model, a task or an incoming message."""
    try:
        prepared = outgoing_editor.prepare(text, channel="telegram_bot", audience="owner",
                                           purpose=purpose, markup="markdown")
    except ValueError:
        # A malformed reference must not suppress a time-sensitive notice.
        prepared = re.sub(r"https?://\S+", "[ссылка не прошла проверку]", text, flags=re.I)
    runs = list(text_runs(prepared))
    # Telegram counts visible UTF-16 units. Keep markup, escapes and destination URLs atomic.
    total = sum(utf16_len(words) for words, _ in runs)
    left, parts = limit - int(total > limit), []
    for words, url in runs:
        size = utf16_len(words)
        if size > left:
            if not url:
                parts.append(escape(clip(words, left + 1), quote=False))
            else:
                parts.append("…")
            break
        parts.append(link(words, url) if url else escape(words, quote=False))
        left -= size
    return "".join(parts)


def with_title(text: str) -> str:
    """Ready text with its first line in bold; the visible characters stay the same."""
    title, newline, rest = text.partition("\n")
    if not rest.strip():
        return escape(text, quote=False)
    return f"<b>{escape(title, quote=False)}</b>{newline}{escape(rest, quote=False)}"


def _line(value: object) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def card(title: str, fields: Sequence[Field] = (), blocks: Sequence[str | Quote] = (),
         note: str = "", *, purpose: str = "notification") -> str:
    """Telegram HTML within one message: when it does not fit, only quotes are shortened."""
    head = [clip(_line(title), TITLE_UNITS), *(
        f"{label} — {clip(_line(value) or 'не указано', FIELD_UNITS)}"
        for label, value in fields)]
    tail = f"\n{note}" if note else ""
    frame = "\n".join(head) + tail + "".join(
        f"\n\n{block.label}\n" if isinstance(block, Quote) else f"\n\n{block}" for block in blocks)
    room = MAX_UNITS - utf16_len(frame)
    parts = [f"<b>{owner_html(head[0], purpose)}</b>", *(f"\n{escape(field, quote=False)}" for field in head[1:])]
    for block in blocks:
        if isinstance(block, str):
            parts.append(f"\n\n{owner_html(block, purpose)}")
            continue
        shown = clip(block.text.strip(), room)
        room -= utf16_len(shown)
        label = f"\n{escape(block.label, quote=False)}" if block.label else ""
        parts.append(f"\n{label}\n<blockquote>{escape(shown, quote=False)}</blockquote>" if shown else "")
    return "".join(parts) + (owner_html(tail, purpose) if tail else "")
