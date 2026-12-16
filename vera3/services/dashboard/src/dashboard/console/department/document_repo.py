"""Read a document and its immutable revisions in one database snapshot."""
from __future__ import annotations

from hashlib import sha256

from sqlalchemy import and_, or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item

from dashboard.console.studio_team import state as st

KIND = "document"
HISTORY = "document_revision"


def _prefix(key: str) -> str:
    # Even for 128-character document IDs the revision key must still fit VARCHAR(128).
    return sha256(key.encode()).hexdigest() + ":"


async def archive(row: st.Row) -> None:
    await st.put(HISTORY, _prefix(row["id"]) + str(row["rev"]), {"snapshot": row, "at": row["at"]})


async def revisions(key: str) -> list[st.Row]:
    stmt = select(Item.kind, Item.body).where(or_(
        and_(Item.kind == KIND, Item.id == key),
        and_(Item.kind == HISTORY, Item.id.startswith(_prefix(key))),
    ))
    async with get_session() as session:
        rows = await session.execute(stmt)
        snapshots = [body if kind == KIND else body["snapshot"] for kind, body in rows]
    return sorted(snapshots, key=lambda row: row["rev"], reverse=True)
