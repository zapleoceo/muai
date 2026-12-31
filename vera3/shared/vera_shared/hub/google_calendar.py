"""The owner's separate, read-only Calendar grant. No Gmail token is used here."""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import ColumnElement, func, literal, or_, select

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


def _work_account(email: str) -> ColumnElement[bool]:
    member = select(ProjectMembershipRow.key).where(
        ProjectMembershipRow.project == "itstep", ProjectMembershipRow.kind == "account",
        func.lower(ProjectMembershipRow.key) == email.lower(),
    ).exists()
    patterns = (literal(email).ilike(pattern) for pattern in ACCOUNT_RULES["itstep"])
    return or_(member, *patterns)


async def personal_calendar_accounts(emails: Iterable[str]) -> set[str]:
    """Which of the addresses are personal, in one query."""
    asked = sorted({email for email in emails if email and "@" in email})
    if not asked:
        return set()
    async with get_session() as db:
        work = (await db.execute(select(*(_work_account(email).label(f"w{n}") for n, email in enumerate(asked))))).one()
    return {email for email, excluded in zip(asked, work, strict=True) if not excluded}


async def personal_calendar_account(email: str) -> bool:
    """Apply the personal hub exclusion at consent and again on every read."""
    return email in await personal_calendar_accounts([email])
