"""The owner's separate, read-only Calendar grant. No Gmail token is used here."""
from __future__ import annotations

from sqlalchemy import func, literal, or_, select

from vera_shared.db.engine import get_session
from vera_shared.db.models import ProjectMembershipRow
from vera_shared.projects.rules import ACCOUNT_RULES

SECRET_NAME = "personal_google_calendar"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
EMAIL_SCOPE = "https://www.googleapis.com/auth/userinfo.email"
SCOPES = (CALENDAR_SCOPE, EMAIL_SCOPE, "openid")
TOKEN_URL = "https://oauth2.googleapis.com/token"
EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"


def calendar_scopes_ok(value: object) -> bool:
    scopes = set(value.split()) if isinstance(value, str) else set()
    return CALENDAR_SCOPE in scopes and scopes.issubset({*SCOPES, "email"})


async def personal_calendar_account(email: str) -> bool:
    """Apply the personal hub exclusion at consent and again on every read."""
    if not email or "@" not in email:
        return False
    member = select(ProjectMembershipRow.key).where(
        ProjectMembershipRow.project == "itstep", ProjectMembershipRow.kind == "account",
        func.lower(ProjectMembershipRow.key) == email.lower(),
    ).exists()
    patterns = (literal(email).ilike(pattern) for pattern in ACCOUNT_RULES["itstep"])
    async with get_session() as db:
        return not await db.scalar(select(or_(member, *patterns)))
