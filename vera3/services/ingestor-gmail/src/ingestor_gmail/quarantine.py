"""A letter that cannot be read must not stop its mailbox.

It is retried a few times with a growing pause while the other letters go on and the cursor
stands still. Then a stub event with the letter's own key takes its place: the letter is
visible, the reason is recorded, and the cursor moves.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic
from typing import Any

import httpx
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from vera_shared.ingest.gmail_ids import event_key
from vera_shared.timeutil import utc_naive_now

from ingestor_gmail.gmail_api import HistoryExpired, ScopeInsufficient, TokenRevoked

MAX_ATTEMPTS = 5
FIRST_PAUSE_S = 30.0
MAX_PAUSE_S = 900.0
#: A refusal from Google or an unexplained database error may be an outage, so it needs this
#: much time besides the attempts.
PATIENCE_S = 6 * 3600.0
_MAILBOX_CODES = (401, 403, 429)
#: Postgres refuses this very content: bad data, a broken constraint, a value over a limit.
_REFUSED_DATA = ("22", "23", "54")


def is_letter_fault(error: Exception) -> bool:
    """False when the whole mailbox or the network is at fault: the caller backs off instead."""
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code not in _MAILBOX_CODES
    return not isinstance(error, (httpx.HTTPError, TokenRevoked, ScopeInsufficient, HistoryExpired))


def _sqlstate(error: Exception) -> str:
    return str(getattr(error.orig, "sqlstate", None) or "") if isinstance(error, DBAPIError) else ""


def is_database_fault(error: Exception) -> bool:
    """A broken connection, a lock or a timeout says nothing about the letter. Refused data does."""
    code = _sqlstate(error)
    if code:
        return not code.startswith(_REFUSED_DATA)
    return isinstance(error, OSError)   # no connection, a timeout


def may_be_outage(error: Exception) -> bool:
    """The driver may refuse the letter's own data before Postgres sees it, then there is no SQLSTATE."""
    return isinstance(error, httpx.HTTPStatusError) or (isinstance(error, SQLAlchemyError) and not _sqlstate(error))


def fault_reason(error: Exception) -> str:
    """Safe for logs and the database: no URL, no text of the letter, no SQL parameters."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"Gmail HTTP {error.response.status_code}"
    return type(error).__name__


@dataclass
class BadLetter:
    attempts: int = 0
    waits: int = 0
    first_at: float = field(default_factory=monotonic)
    retry_at: float = 0.0
    reason: str = ""

    def failed(self, error: Exception) -> bool:
        """Count one attempt. True when it is time to give up. A database fault only waits."""
        self.reason = fault_reason(error)
        self.waits += 1
        self.retry_at = monotonic() + min(MAX_PAUSE_S, FIRST_PAUSE_S * 2 ** min(self.waits - 1, 10))
        if is_database_fault(error):
            return False
        self.attempts += 1
        patient = may_be_outage(error) and monotonic() - self.first_at < PATIENCE_S
        return self.attempts >= MAX_ATTEMPTS and not patient


def _headers(msg: dict | None) -> dict[str, str]:
    try:
        rows = msg["payload"]["headers"] if msg else []
        return {str(h["name"]).lower(): str(h["value"])[:300] for h in rows}
    except (KeyError, TypeError):
        return {}


def _arrived(msg: dict | None) -> datetime:
    try:
        return datetime.fromtimestamp(int(msg["internalDate"]) / 1000, UTC).replace(tzinfo=None)
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        return utc_naive_now()


def quarantine_event(account: str, mid: str, letter: BadLetter, msg: dict | None) -> dict[str, Any]:
    """The stub in place of the letter. `metadata.quarantine` finds them all."""
    headers = _headers(msg)
    sender, to, subject = (headers.get(name, "") for name in ("from", "to", "subject"))
    direction = "sent" if account.lower() in sender.lower() else "received"
    role = "self" if direction == "sent" else "counterparty"
    author = "Я" if role == "self" else sender or "(unknown)"
    return {
        "source": "gmail", "source_event_id": event_key(account, mid), "account": account,
        "category": "email", "occurred_at": _arrived(msg),
        "content_text": (f"Author: {author} [{role}]\nFrom: {sender}\nTo: {to}\nSubject: {subject}\n"
                         f"Direction: {direction}\n---\n"
                         f"Письмо пришло, но его текст не разобран ({letter.reason}). Письмо {mid} есть в Gmail."),
        "metadata_": {"direction": direction, "author_role": role, "author_label": author,
                      "subject": subject, "from": sender, "to": to,
                      "quarantine": {"reason": letter.reason, "attempts": letter.attempts, "message_id": mid}},
    }
