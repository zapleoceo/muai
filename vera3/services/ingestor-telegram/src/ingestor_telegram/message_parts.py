"""Parts of a Telegram message shared by the live userbot, the catch-up and the history backfill."""
from __future__ import annotations

from typing import Any

#: Checked in this order: a voice note is also a document, a video note is also a video.
_TIMED = ("voice", "video_note", "video", "audio")


def media_of(msg: Any) -> tuple[str | None, dict[str, Any]]:
    """Media kind and its metadata. Always reported, or a message without text would be lost."""
    if getattr(msg, "photo", None):
        return "photo", {}
    for kind in _TIMED:
        media = getattr(msg, kind, None)
        if media:
            return kind, {"duration_s": getattr(media, "duration", None)}
    if sticker := getattr(msg, "sticker", None):
        return "sticker", {"emoji": getattr(sticker, "alt", None) or "",
                           "mime": getattr(sticker, "mime_type", "") or ""}
    if document := getattr(msg, "document", None):
        return "document", {"mime": getattr(document, "mime_type", None),
                            "size": getattr(document, "size", None)}
    if media := getattr(msg, "media", None):
        return type(media).__name__.lower(), {}
    return None, {}


def body_text(text: str, media_kind: str | None, media_meta: dict[str, Any]) -> str:
    """The text with a media placeholder. Empty only for a message with neither."""
    if not media_kind:
        return text
    if text:
        return f"[{media_kind}] {text}"
    if media_meta.get("duration_s"):
        return f"[{media_kind}: {media_meta['duration_s']}s]"
    if media_meta.get("emoji"):
        return f"[sticker: {media_meta['emoji']}]"
    return f"[{media_kind}]"


def sender_label(sender: Any) -> tuple[str, str | None]:
    """Display name with the username, and the username alone."""
    if not sender:
        return "(unknown)", None
    name = getattr(sender, "first_name", "") or ""
    if getattr(sender, "last_name", None):
        name += " " + sender.last_name
    username = getattr(sender, "username", None)
    return (f"{name} (@{username})" if username else name), username


def telegram_event_key(slot_id: str, chat_id: int, msg_id: int) -> str:
    """events.source_event_id. chat_id is the marked peer id, the same as Telethon's dialog.id."""
    prefix = "tg" if slot_id == "primary" else f"tg:{slot_id}"
    return f"{prefix}:{chat_id}:{msg_id}"
