"""Queue a full reread of one Mono profile; the sync loop then reads it at its own bank-safe pace.

Run: python -m dashboard.console.finance.mono_rescan self
"""
from __future__ import annotations

import asyncio
import sys
import time

from vera_shared.db.engine import close_engine, init_engine

from dashboard.console.finance import mono, mono_sync
from dashboard.console.studio_team import state as st


async def rescan(owner: str, now: int) -> int:
    """Move the archive cursors to now and return how many accounts will be reread. No bank request here."""
    async with st.atomic():
        doc = await st.require(mono_sync.STORE, owner)
        active = [a for a in doc["accounts"].values() if a["active"]]
        for account in active:
            account["cursor"] = now
        # A changed `due` makes a tick already waiting for the bank drop its result and its cursor.
        due = max(doc.get("due", 0), now + mono_sync.INTERVAL) + 1
        await st.put(mono_sync.STORE, owner, {**doc, "due": due})
    return len(active)


async def main(owner: str) -> None:
    await init_engine()
    try:
        print(f"{owner}: {await rescan(owner, int(time.time()))}")
    finally:
        await close_engine()


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in mono.OWNERS:
        raise SystemExit("usage: mono_rescan " + "|".join(mono.OWNERS))
    asyncio.run(main(sys.argv[1]))
