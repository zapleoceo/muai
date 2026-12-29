"""Proof for the IT STEP memory lane. A source match is not a reader grant."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.knowledge.accounts import WORK_CONTOUR, SourceAccounts, load_accounts
from vera_shared.projects.rules import chat_key

WORK_MEMORY = "itstep_memory_rules"
WORK_SOURCES = frozenset({"gmail", "slack", "telegram"})


def _chat(row: EventRow) -> str | None:
    if row.source != "telegram":
        return None
    try:
        return str(chat_key((row.metadata_ or {}).get("chat_id")))
    except (TypeError, ValueError):
        return None


async def known_work_rows(s: AsyncSession, rows: Iterable[EventRow],
                          accounts: SourceAccounts | None = None) -> set[int]:
    candidates = [row for row in rows if row.source in WORK_SOURCES]
    if not candidates:
        return set()
    accounts = accounts if accounts is not None else await load_accounts(s)
    registry = accounts.registry((row.source, row.account or "") for row in candidates)
    chat_ids = {row.id: key for row in candidates if (key := _chat(row)) is not None}
    projects: dict[str, set[str]] = defaultdict(set)
    if chat_ids:
        for key, project in await s.execute(select(ProjectMembershipRow.key, ProjectMembershipRow.project)
                .where(ProjectMembershipRow.kind == "chat", ProjectMembershipRow.key.in_(set(chat_ids.values())))):
            projects[key].add(project)
    kept = set()
    for row in candidates:
        source = registry.get((row.source, row.account or ""))
        if source is None or not source.enabled or source.revoked:
            continue
        if row.source == "telegram":
            if projects.get(chat_ids.get(row.id, "")) == {WORK_CONTOUR}:
                kept.add(row.id)
        elif source.contour == WORK_CONTOUR:
            kept.add(row.id)
    return kept
