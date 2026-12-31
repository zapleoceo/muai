"""Policy for the owner's dedicated Claude Duet Telegram connector."""
from __future__ import annotations

import os

from vera_shared import flags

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
OPERATIONS = {"scheduled": READ, "chats": READ, "history": READ, "search": SEARCH, "prepare": SEND, "status": SEND,
              "upload_part": SEND, "check": SEND, "send_direct": DIRECT, "file": READ}

# The MCP hub reaches the same connector for these agents through the trusted
# internal path (/mcp/telegram-hub -> /hub/{operation}). Never direct send, never rules.
HUB_REALM = "telegram_hub"
HUB_PATH = "/mcp/telegram-hub"
HUB_FAMILY = "hub:"
HUB_AGENTS = frozenset({ACTOR, "dot"})
HUB_OPERATIONS = ("scheduled", "chats", "history", "search", "prepare", "status", "check", "file", "upload_part")
HUB_SCOPES = (READ, SEARCH, SEND)
# The weekly BEER AI post: its own agent, only a photo post and the status of it. The userbot
# (duet_standing) also limits the chats and the arguments. Not in HUB_AGENTS on purpose.
EDITOR = "beer-ai-editor"
EDITOR_OPERATIONS = ("upload_part", "prepare", "status")


def hub_operations(agent: str) -> tuple[str, ...]:
    """What this hub agent may do with Telegram, nothing for a stranger."""
    if agent in HUB_AGENTS:
        return HUB_OPERATIONS
    return EDITOR_OPERATIONS if agent == EDITOR else ()


def pinned_client() -> str:
    if not flags.on("ROOM_OAUTH_ENABLED"):
        return ""
    return os.getenv("TELEGRAM_DUET_CLIENT_ID", "").strip()


def discovery_enabled() -> bool:
    """Setup exposes only standard resource metadata, so the client can perform DCR before pinning."""
    return bool(pinned_client()) or (
        flags.on("ROOM_OAUTH_ENABLED") and flags.on("TELEGRAM_DUET_SETUP"))


def client_for_realm(realm: str, client_id: str | None) -> bool:
    """The dedicated registration can receive only Telegram, including on refresh."""
    pinned = pinned_client()
    if realm == TELEGRAM:
        return bool(pinned and client_id == pinned)
    return not pinned or client_id != pinned
