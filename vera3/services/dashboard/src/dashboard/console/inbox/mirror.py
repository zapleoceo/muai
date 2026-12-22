"""While the old record is still written as a mirror: its pulse and a visible comparison with inbox_items."""
from __future__ import annotations

import logging
from datetime import timedelta

from vera_shared.db.engine import get_session
from vera_shared.inbox.parity import mismatches

from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
EVERY = timedelta(minutes=10)
KEY = ("inbox", "parity")
# Left by a batch that the switch interrupted. Its reserved events would otherwise never be recovered.
_BATCH = frozenset({"job", "job_project", "job_policy", "ids", "batch", "error", "lock", "until", "pending"})


async def pulse() -> None:
    async with st.atomic():
        cfg = await st.find("inbox", "config")
        if not cfg or not cfg.get("enabled") or (cfg.get("until") or "") > st.clock():
            return
        kept = {k: v for k, v in cfg.items() if k not in _BATCH}
        await st.put("inbox", "config", {**kept, "checked": st.clock(), "detail": "Разбор включён · один диспетчер"})


async def compare() -> int | None:
    """Zero is expected. Only document keys go to the log, never their contents."""
    async with get_session() as db:
        if db.get_bind().dialect.name != "postgresql":
            return None
    count, sample = await mismatches()
    await st.put(*KEY, {"at": st.clock(), "mismatches": count, "sample": sample})
    if count:
        log.warning("inbox parity: %d mismatches, for example %s", count, ", ".join(sample))
    else:
        log.info("inbox parity: 0 mismatches")
    return count
