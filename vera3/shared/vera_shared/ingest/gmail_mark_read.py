"""Contract of the only Gmail write, removing UNREAD: switch, addresses, request, bulk reasons."""
from __future__ import annotations

import os
from typing import Annotated

from pydantic import BaseModel, Field

INGESTOR_URL = "http://ingestor-gmail:8000"
PATH = "/internal/mark_read"
DASHBOARD_URL = "http://dashboard:8000"
PERMIT_PATH = "/internal/mark_read/permit"
AUDIT_KIND = "gmail_mark_read"  # `mcp_audit`: one row per letter and answer, `args.tries` counts repeats
NOT_ADMITTED = "not_admitted"
# Prefixes of answers that may change by themselves. Every other answer is final for a letter.
TEMPORARY = (NOT_ADMITTED, "permit_unavailable", "google_unavailable", "google_http_429", "google_http_5")
# Everything `ingestor_gmail.message_parse.bulk_markers` may write into `metadata.bulk`.
BULK_REASONS = frozenset({"list-unsubscribe", "list-id", "precedence", "category_promotions",
                          "category_social", "category_forums"})


class MarkRead(BaseModel):
    """One letter and the saved decision the caller has seen."""

    event_id: Annotated[int, Field(ge=1)]
    message_id: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{1,32}$")]
    account: Annotated[str, Field(min_length=3, max_length=255)]
    decision: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def mode() -> str:
    """GMAIL_MARK_READ: off (default and any unknown value), dry_run or on."""
    value = os.environ.get("GMAIL_MARK_READ", "").strip().lower()
    return value if value in ("dry_run", "on") else "off"
