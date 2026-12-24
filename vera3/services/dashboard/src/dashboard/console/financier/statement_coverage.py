"""Were the owner's statements read for these days? Without that "no such posting" proves nothing."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from vera_shared.db.engine import get_session
from vera_shared.finance.scope import OWNER_DOC, mono_docs

from dashboard.console.finance import bybit_ledger, bybit_sync
from dashboard.console.financier.deps import has_table, naive
from dashboard.console.studio_team import state as st

LAG = timedelta(days=1)  # the banks are read with a delay, a later posting starts a new review by itself
_BYBIT = ("deposit", "withdrawal")  # the history endpoints that give postings


def _seconds(at: datetime) -> int:
    return int(at.replace(tzinfo=UTC).timestamp())


def _mono(doc: dict[str, Any], key: str, low: datetime, high: datetime) -> bool:
    account = doc.get("accounts", {}).get(key) or {}
    since, cursor, recent = doc.get("since"), account.get("cursor"), account.get("recent")
    if since is None or cursor is None or not recent:
        return False
    # `cursor` goes back in time to `since`. A closed account has nothing newer to read.
    return max(since, cursor) <= _seconds(low) and (recent >= _seconds(high) or not account.get("active", True))


async def _bybit(scope: str, low: datetime, high: datetime, now: datetime) -> bool:
    if not await has_table("fin_sync_state") or _seconds(low) * 1000 < bybit_ledger._backfill_start(_seconds(now) * 1000):
        return False
    async with get_session() as db:
        read = dict((await db.execute(text(
            "SELECT endpoint, cursor_ms FROM fin_sync_state WHERE source = 'bybit' AND scope = :scope"),
            {"scope": scope})).tuples().all())
    if any((read.get(name) or 0) < _seconds(high) * 1000 for name in _BYBIT):
        return False
    day = low
    while day.date() <= max(low, high).date():  # card operations are kept by month
        month = day.replace(tzinfo=UTC).astimezone(st.TZ)
        page = await st.find(bybit_sync.STORE, f"{scope}/{month:%Y-%m}")
        following = (month.replace(day=1, hour=0, minute=0, second=0, microsecond=0) + timedelta(days=32)).replace(day=1)
        if not page or not page["at"] or naive(datetime.fromisoformat(page["at"])) < min(high, naive(following)):
            return False
        day += timedelta(days=1)
    return True


async def gaps(refs: set[str], low: datetime, high: datetime, now: datetime) -> list[str]:
    """Sources whose statements were not read from `low` to `high`. Naive UTC."""
    high = min(high, now - LAG)
    own = next((doc for doc in await mono_docs() if doc["id"] == OWNER_DOC), {})
    missing = set()
    for ref in refs:
        source, _, key = ref.partition(":")
        read = (_mono(own, key, low, high) if source == "mono"
                else await _bybit(key, low, high, now) if source == "bybit" else False)
        if not read:
            missing.add(source)
    return sorted(missing)
