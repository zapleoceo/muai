"""Contract of the only Gmail write, removing UNREAD: switch, addresses, request, bulk reasons."""
from __future__ import annotations

import json
import re
from typing import Annotated

from pydantic import BaseModel, Field

from vera_shared import flags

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
    exact: bool = False  # caller and both services must agree on the pilot mode


MAX_EXACT = 10


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate exact-scope key")
    return values


def exact_scope() -> frozenset[tuple[str, str]] | None:
    """Absent => existing mode. Explicit malformed/empty list => nobody. Never log the list."""
    raw = flags.optional_text("GMAIL_MARK_READ_EXACT")
    if raw is None:
        return None
    if len(raw) > 4096:
        return frozenset()
    try:
        items = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return frozenset()
    if not isinstance(items, list) or len(items) > MAX_EXACT:
        return frozenset()
    found = set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {"account", "message_id"}:
            return frozenset()
        account, letter = item["account"], item["message_id"]
        if (not isinstance(account, str) or not 3 <= len(account) <= 255
                or account != account.strip() or not isinstance(letter, str)
                or not re.fullmatch(r"[0-9a-fA-F]{1,32}", letter)):
            return frozenset()
        found.add((account.casefold(), letter))
    return frozenset(found)


def scoped(asked: MarkRead, scope: frozenset[tuple[str, str]] | None) -> bool:
    """Fail closed if caller and service configurations disagree, before contacting Gmail."""
    return (not asked.exact if scope is None else
            asked.exact and (asked.account.casefold(), asked.message_id) in scope)


def mode() -> str:
    """GMAIL_MARK_READ: off (default and any unknown value), dry_run or on."""
    return flags.mode("GMAIL_MARK_READ")
