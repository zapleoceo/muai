"""Google access the owner gave to Vera himself through the Pult: rows of the owner_actions journal."""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import OwnerActionRow as Row
from vera_shared.inbox import owner_actions

GOOGLE = "google"
GRANTED = "app_access_granted"
# Only the finished consent writes this name. The journal endpoint always writes "owner", also for an agent over MCP.
BY_CONSENT = "google_consent"
log = logging.getLogger(__name__)


async def remember_grant(email: str, scope: str) -> None:
    """The access already works. A failed record only leaves the usual alarm."""
    try:
        await owner_actions.record(system=GOOGLE, account=email, action=GRANTED, params={"scope": scope},
                                   source="console", recorded_by=BY_CONSENT)
    except (SQLAlchemyError, ValueError) as error:
        log.warning("Google grant is not in the journal: %s", type(error).__name__)


async def granted_scope(account: str, since: datetime, until: datetime) -> str | None:
    """What the owner connected on this account in the interval, the latest one."""
    async with get_session() as s:
        params = await s.scalar(select(Row.params).where(
            Row.system == GOOGLE, Row.account == account.casefold(), Row.action == GRANTED,
            Row.source == "console", Row.recorded_by == BY_CONSENT, Row.confirmed.is_(True),
            Row.at >= since, Row.at <= until).order_by(Row.at.desc(), Row.id.desc()).limit(1))
    return None if params is None else str(params.get("scope") or "")
