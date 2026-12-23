"""Switch and address of the only Gmail write: removing UNREAD from one message."""
from __future__ import annotations

import os

INGESTOR_URL = "http://ingestor-gmail:8000"
PATH = "/internal/mark_read"


def mode() -> str:
    """GMAIL_MARK_READ: off (default and any unknown value), dry_run or on."""
    value = os.environ.get("GMAIL_MARK_READ", "").strip().lower()
    return value if value in ("dry_run", "on") else "off"
