"""Single-use challenge for a Room session already verified under its lease lock."""

import hashlib
import secrets
from datetime import UTC, datetime

from sqlalchemy import case, delete, or_
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow

KIND = "room_hub_challenge"


def _key(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


async def issue(db: AsyncSession, session: RoomLeaseInstanceRow) -> str:
    now = datetime.now(UTC).timestamp()
    await db.execute(delete(Item).where(
        Item.kind == KIND,
        or_(Item.body["instance"].as_string() == session.instance_id,
            case((Item.kind == KIND, Item.body["expires"].as_float())) <= now),

    ).execution_options(synchronize_session=False))
    secret = secrets.token_urlsafe(32)
    db.add(Item(kind=KIND, id=_key(secret), body={
        "instance": session.instance_id, "epoch": session.epoch,
        "expires": now + 60,
    }))
    await db.flush()
    return secret


async def lock_origin(db: AsyncSession, secret: str) -> RoomLeaseInstanceRow | None:
    """Resolve server-issued metadata before taking the Room lock. Consume rechecks after lock."""
    if not isinstance(secret, str) or len(secret) != 43 or not secret.isascii():
        return None
    record = await db.get(Item, (KIND, _key(secret)), populate_existing=True)
    if record is None or record.body["expires"] <= datetime.now(UTC).timestamp():
        return None
    row = await db.get(RoomLeaseInstanceRow, record.body["instance"], with_for_update=True, populate_existing=True)
    return row if row and row.epoch == record.body["epoch"] else None


async def consume(db: AsyncSession, secret: str, session: RoomLeaseInstanceRow) -> bool:
    """Caller commits even on rejection. No grant or binding is created here."""
    query = delete(Item).where(Item.kind == KIND, Item.id == _key(secret)).returning(Item.body)
    proof = await db.scalar(query)
    return bool(proof and proof["instance"] == session.instance_id
                and proof["epoch"] == session.epoch
                and proof["expires"] > datetime.now(UTC).timestamp())
