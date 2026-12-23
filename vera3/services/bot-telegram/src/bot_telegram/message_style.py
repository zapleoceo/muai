"""One look for what Vera's bot writes to its owner: title, fields, quote, note.

Pure functions, no aiogram. Someone else's text always goes into a quote, times are the owner's.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from html import escape

from vera_shared.telegram_text import MAX_UNITS, clip, utf16_len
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


def with_title(text: str) -> str:
    """Ready text with its first line in bold; the visible characters stay the same."""
    title, newline, rest = text.partition("\n")
    if not rest.strip():
        return escape(text, quote=False)
    return f"<b>{escape(title, quote=False)}</b>{newline}{escape(rest, quote=False)}"


def _line(value: object) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def card(title: str, fields: Sequence[Field] = (), blocks: Sequence[str | Quote] = (),
         note: str = "") -> str:
    """Telegram HTML within one message: when it does not fit, only quotes are shortened."""
    head = [clip(_line(title), TITLE_UNITS), *(
        f"{label} — {clip(_line(value) or 'не указано', FIELD_UNITS)}"
        for label, value in fields)]
    tail = f"\n{note}" if note else ""
    frame = "\n".join(head) + tail + "".join(
        f"\n\n{block.label}\n" if isinstance(block, Quote) else f"\n\n{block}" for block in blocks)
    room = MAX_UNITS - utf16_len(frame)
    parts = [with_title("\n".join(head)) if len(head) > 1 else f"<b>{escape(head[0], quote=False)}</b>"]
    for block in blocks:
        if isinstance(block, str):
            parts.append(f"\n\n{escape(block, quote=False)}")
            continue
        shown = clip(block.text.strip(), room)
        room -= utf16_len(shown)
        label = f"\n{escape(block.label, quote=False)}" if block.label else ""
        parts.append(f"\n{label}\n<blockquote>{escape(shown, quote=False)}</blockquote>" if shown else "")
    return "".join(parts) + escape(tail, quote=False)
