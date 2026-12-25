"""Signed, bounded messages on the private owner MCP to dashboard channel."""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import time
from contextvars import ContextVar
from typing import Any

from vera_shared import flags
from vera_shared.redact_view import redact_tree
from vera_shared.room.personal import plain_agent

VIA_MCP: ContextVar[bool] = ContextVar("via_pult_mcp", default=False)
#: Name of the calling agent. Only the signed envelope sets it, never the request itself. None: the owner's own login.
ACTOR: ContextVar[str | None] = ContextVar("pult_actor", default=None)
#: The verified Room seat of the agent: `session` and `instance`. MCP checks the handle, the caller cannot write it.
SEAT: ContextVar[dict[str, str] | None] = ContextVar("pult_seat", default=None)
PATH = "/internal/pult-mcp"
MAX_BYTES = 384 * 1024
WINDOW = 30


def permitted(actor: str) -> bool:
    # An older entry `hub/<agent>` opens the Pult to that agent under its one name.
    names = {plain_agent(s.strip()) for s in flags.text("PULT_MCP_CLIENTS").split(",")}
    return (isinstance(actor, str) and actor not in {"unknown", "hub"}
            and re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", actor) is not None
            and actor in names)


def _signature(raw: bytes) -> str:
    key = os.getenv("PULT_MCP_KEY", "")
    if not re.fullmatch("[0-9a-fA-F]{64}", key):
        raise PermissionError
    return hmac.digest(bytes.fromhex(key), b"pult-v1\n" + raw, "sha256").hex()


def encode_call(actor: str, payload: dict[str, Any], seat: dict[str, str] | None = None) -> tuple[bytes, str]:
    if not permitted(actor):
        raise PermissionError
    if redact_tree(payload) != payload:
        raise ValueError("Credentials are not accepted.")
    if seat:
        payload = {**payload, "seat": seat}
    raw = json.dumps({"actor": actor, "payload": payload, "nonce": secrets.token_hex(16),
                      "time": int(time.time())}, ensure_ascii=False, allow_nan=False).encode()
    if len(raw) > MAX_BYTES:
        raise ValueError("Слишком большой запрос.")
    return raw, _signature(raw)


class SignedCalls:
    """One replay window per dashboard worker. No request bodies in the cache."""

    def __init__(self) -> None:
        self._expires: dict[str, int] = {}

    def accept(self, raw: bytes, signature: str) -> tuple[str, dict[str, Any]]:
        if (len(raw) > MAX_BYTES or not re.fullmatch("[a-f0-9]{64}", signature)
                or not hmac.compare_digest(signature, _signature(raw))):
            raise PermissionError
        data = json.loads(raw)
        actor, nonce, stamp = data["actor"], data["nonce"], data["time"]
        now = int(time.time())
        if (not permitted(actor) or abs(now - stamp) > WINDOW
                or not re.fullmatch("[0-9a-f]{32}", nonce)):
            raise PermissionError
        self._expires = {n: t for n, t in self._expires.items() if t >= now}
        if nonce in self._expires or len(self._expires) >= 4096:
            raise PermissionError
        self._expires[nonce] = stamp + WINDOW
        return actor, data["payload"]
