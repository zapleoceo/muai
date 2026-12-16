"""Telegram peer IDs shared by the live userbot, search and historical import."""

from __future__ import annotations

from typing import Any

_CHANNEL_SHIFT = 10**12


def reply_metadata(message: Any) -> dict[str, int | bool]:
    """Только ссылка внутри того же диалога. Не сохраняем номер из чужого чата."""
    header = getattr(message, "reply_to", None)
    if header is None:
        return {}
    if getattr(header, "reply_to_peer_id", None) is not None:
        return {"external_reply": True}
    mid = getattr(header, "reply_to_msg_id", None)
    return {"reply_to_msg_id": mid} if type(mid) is int and mid > 0 else {}


def marked_chat_id(meta: dict[str, Any]) -> int | None:
    """One id per chat, as dialog.id: accept old raw IDs with an explicit peer type."""
    raw = meta.get("chat_id")
    if not isinstance(raw, int) or isinstance(raw, bool):
        return None
    if raw == 0:
        return None
    if raw < 0:
        return raw
    chat_type = meta.get("chat_type") or ""
    if chat_type in ("chat", "chatfull"):
        return -raw
    if isinstance(chat_type, str) and chat_type.startswith("channel"):
        return -(_CHANNEL_SHIFT + raw)
    if chat_type == "user" or meta.get("chat_kind") == "private":
        return raw
    return None


def stored_chat_ids(marked: int) -> tuple[str, ...]:
    """Both spellings a chat may have in events.metadata (marked, and raw from the live path)."""
    if marked <= -_CHANNEL_SHIFT:
        return (str(marked), str(-marked - _CHANNEL_SHIFT))
    if marked < 0:
        return (str(marked), str(-marked))
    return (str(marked),)


def chat_filter(chat_id: int | str) -> tuple[str, dict[str, str]]:
    """Indexed exact match plus the correctly typed legacy spelling, on SQLite and PG."""
    key = str(chat_id)
    cid = "CAST(events.metadata->>'chat_id' AS TEXT)"
    kind = "COALESCE(events.metadata->>'chat_type', '')"
    params = {"chat": key}
    direct = f"{cid} = :chat"
    try:
        marked = int(key)
    except ValueError:
        return direct, params
    if marked >= 0:
        # A raw group/channel id can have the same digits as a private conversation.
        return (
            f"({direct} AND ({kind} = 'user' OR events.metadata->>'chat_kind' = 'private') "
            f"AND {kind} NOT IN ('chat','chatfull') AND {kind} NOT LIKE 'channel%')",
            params,
        )
    params["legacy"] = stored_chat_ids(marked)[1]
    typed = (
        f"{kind} LIKE 'channel%'" if marked <= -_CHANNEL_SHIFT else f"{kind} IN ('chat','chatfull')"
    )
    return f"({direct} OR ({cid} = :legacy AND {typed}))", params


def peer_sql(*, aliased: bool = False) -> str:
    """Text form of a marked id for grouped queries, without casting malformed JSON."""
    md = "e.metadata" if aliased else "metadata"
    cid = f"CAST({md}->>'chat_id' AS TEXT)"
    kind = f"({md}->>'chat_type')"
    return f"""(CASE
        WHEN length({cid}) BETWEEN 1 AND 12 AND ltrim({cid}, '0123456789') = ''
             AND substr({cid}, 1, 1) <> '0'
        THEN CASE
            WHEN {kind} IN ('chat', 'chatfull') THEN '-' || {cid}
            WHEN {kind} LIKE 'channel%' THEN CAST(-{_CHANNEL_SHIFT} - CAST({cid} AS BIGINT) AS TEXT)
            WHEN {kind} = 'user' OR {md}->>'chat_kind' = 'private' THEN {cid}
            ELSE NULL END
        WHEN substr({cid}, 1, 1) = '-' THEN {cid}
        ELSE NULL END)"""
