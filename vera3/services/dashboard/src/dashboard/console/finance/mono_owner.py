"""Whose money a Mono connection holds: the card may be issued to another person. The sync keeps this setting.

Run: python -m dashboard.console.finance.mono_owner <connection> own|other
"""
from __future__ import annotations

import asyncio
import sys

from vera_shared.db.engine import close_engine, init_engine
from vera_shared.finance.scope import OWNER_DOC, OWNER_FIELD

from dashboard.console.finance import mono, mono_sync
from dashboard.console.studio_team import state as st

CHOICES = {"own": True, "other": False}


async def assign(connection: str, own: bool) -> int:
    """Mark the connection as the owner's money or take the mark off; return how many accounts it covers."""
    if connection == OWNER_DOC:
        raise ValueError("the owner's own connection has no such setting")
    async with st.atomic():
        doc = await st.require(mono_sync.STORE, connection)
        body = {name: value for name, value in doc.items() if name != OWNER_FIELD}
        await st.put(mono_sync.STORE, connection, {**body, OWNER_FIELD: OWNER_DOC} if own else body)
    return len(doc["accounts"])


async def main(connection: str, choice: str) -> None:
    await init_engine()
    try:
        print(f"{connection}: {choice}, {await assign(connection, CHOICES[choice])}")
    finally:
        await close_engine()


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in mono.OWNERS or sys.argv[1] == OWNER_DOC or sys.argv[2] not in CHOICES:
        raise SystemExit("usage: mono_owner " + "|".join(set(mono.OWNERS) - {OWNER_DOC}) + " " + "|".join(CHOICES))
    asyncio.run(main(sys.argv[1], sys.argv[2]))
