"""Minimal actionable routing for tests creating cards through Room MCP."""
from __future__ import annotations

import hashlib

ROUTING = {"project": "Vera", "responsible": "editor", "next_action": "Review draft", "auto_pickup": True}


def signal_key(issued):
    """What the hook reports for a handle: its id and the digest of its secret."""
    ident, _, secret = issued["instance"].partition("~")
    return f"{ident}~{hashlib.sha256(secret.encode()).hexdigest()}"
