"""Strict wire format for Dot's audited ordinary-closure approval."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from vera_shared.redact import redact_secrets
from vera_shared.text_limits import MAX_TEXT_CHARS

DESTINATION = "office-closure-sender"
MAGIC = "OFFICE_CLOSURE_PERMIT_V1"
PREFIX = MAGIC + "\n"
ID_PREFIX = "office-closure-permit-v1-"
MAX_AGE = timedelta(minutes=10)
ID_PATTERN = re.compile(r"office-closure-permit-v1-([1-9][0-9]{0,18})-([1-3])-([a-z0-9]{8,32})")
_FIELDS = {"verified_at", "allow_until", "result", "check", "start", "spent"}


@dataclass(frozen=True, slots=True)
class RoomPermit:
    event_id: int
    attempt: int
    verified_at: datetime
    allow_until: datetime
    result: str
    check: str
    start: str
    spent: str


def reserved_room_permit(body: str, to: str | None, message_id: str | None) -> bool:
    return (MAGIC in body.upper() or to == DESTINATION
            or bool(message_id and message_id.startswith(ID_PREFIX)))


def _unique_pairs(pairs: list[tuple[str, str]]) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, val in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = val
    return result


def parse_room_permit(body: str, message_id: str, now: datetime) -> RoomPermit:
    match = ID_PATTERN.fullmatch(message_id)
    if not match or not body.startswith(PREFIX) or len(body) > MAX_TEXT_CHARS:
        raise ValueError("invalid closure permit envelope")
    try:
        params = json.loads(body[len(PREFIX):], object_pairs_hook=_unique_pairs)
        if (type(params) is not dict or set(params) != _FIELDS
                or any(type(value) is not str or not 1 <= len(value.strip()) <= MAX_TEXT_CHARS
                       for value in params.values())):
            raise ValueError("invalid fields")
        for value in params.values():
            if redact_secrets(value) != value:
                raise ValueError("secret-like field")
            if any(ord(char) < 32 or ord(char) == 127 for char in value):
                raise ValueError("control character")
        verified = datetime.fromisoformat(params.pop("verified_at"))
        allow = datetime.fromisoformat(params.pop("allow_until"))
        if verified.tzinfo is None or allow.tzinfo is None or now.tzinfo is None:
            raise ValueError("time zone required")
        verified, allow = verified.astimezone(UTC), allow.astimezone(UTC)
        if not verified <= now < allow <= verified + MAX_AGE:
            raise ValueError("expiry or verification outside allowed window")
        event_id, attempt = map(int, match.groups()[:2])
        if event_id > 2**63 - 1:
            raise ValueError("event out of range")
        return RoomPermit(event_id, attempt, verified, allow, **params)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("invalid closure permit fields or expiry") from exc
