"""Policy for the owner's dedicated Claude Duet Telegram connector."""
from __future__ import annotations

import os

OAUTH_ORIGIN = "https://dima.veranda.my"
TELEGRAM = "telegram"
PATH = "/mcp/telegram"
RESOURCE = OAUTH_ORIGIN + PATH
ACTOR = "claude-duet"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
READ = "telegram:read"
SEARCH = "telegram:search"
SEND = "telegram:send"
# Sending without the bot button: granted only by its own consent checkbox.
DIRECT = "telegram:send.direct"
# Rules change how incoming messages are handled (even sent to a model): own checkbox.
RULES = "telegram:rules"
SCOPES = [READ, SEARCH, SEND, DIRECT, RULES]
OPERATIONS = {"chats": READ, "history": READ, "search": SEARCH, "prepare": SEND, "status": SEND,
              "send_direct": DIRECT}


def pinned_client() -> str:
    if os.getenv("ROOM_OAUTH_ENABLED") != "1":
        return ""
    return os.getenv("TELEGRAM_DUET_CLIENT_ID", "").strip()


def discovery_enabled() -> bool:
    """Setup exposes only standard resource metadata, so the client can perform DCR before pinning."""
    return bool(pinned_client()) or (
        os.getenv("ROOM_OAUTH_ENABLED") == "1" and os.getenv("TELEGRAM_DUET_SETUP") == "1")


def client_for_realm(realm: str, client_id: str | None) -> bool:
    """The dedicated registration can receive only Telegram, including on refresh."""
    pinned = pinned_client()
    if realm == TELEGRAM:
        return bool(pinned and client_id == pinned)
    return not pinned or client_id != pinned
