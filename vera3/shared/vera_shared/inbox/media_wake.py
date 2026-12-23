"""Wake the dispatcher as soon as a photo or a voice message has its text."""
from __future__ import annotations

from sqlalchemy import text

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.timeutil import utc_naive_now

MEDIA = "media"


async def wake_media(event_id: int) -> bool:
    """Make the waiting job due now. A job without a media wait, a running one or a finished one stays as it is."""
    async with get_session() as db:
        job = await db.get(Item, ("inbox_job", str(event_id)), with_for_update=True)
        if job is None or job.body.get("state") != "specialist" or job.body.get("fence") or not job.body.get("due"):
            return False
        receipt = await db.get(Item, ("inbox_receipt", str(event_id)))
        if receipt is None or receipt.body.get("decision") != "pending" or receipt.body.get("reaction") != MEDIA:
            return False
        job.body = {**job.body, "due": utc_naive_now().isoformat(timespec="microseconds")}
        if db.get_bind().dialect.name == "postgresql":
            await db.execute(text("SELECT pg_notify('inbox_dispatch', '')"))
        return True
