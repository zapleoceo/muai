"""Verify a Hub response without applying any grants or editing a passport."""

from dataclasses import asdict
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.hub.room_binding import ConfirmedBinding
from vera_shared.hub.room_challenge import consume, lock_origin
from vera_shared.room.hub_pairing import PENDING

from vera_hub.auth import AgentCtx


async def verify_response(
    db: AsyncSession, session: RoomLeaseInstanceRow, actor: AgentCtx, secret: str,
) -> ConfirmedBinding | None:
    """Caller holds the Room row lock. Result still needs Room-side approval."""
    if not await consume(db, secret, session):
        return None
    agent = await db.scalar(
        select(HubAgentRow).where(HubAgentRow.id == actor.id)
        .execution_options(populate_existing=True).with_for_update()
    )
    if not agent or not agent.enabled:
        return None
    proof = ConfirmedBinding(session.instance_id, session.epoch, agent.id, agent.access_generation)
    await db.merge(Item(kind=PENDING, id=session.instance_id, body={
        "proposal": asdict(proof), "expires": datetime.now(UTC).timestamp() + 60,
    }))
    await db.flush()
    return proof


async def respond(db: AsyncSession, actor: AgentCtx, challenge: str) -> ConfirmedBinding | None:
    """A Hub caller supplies only the Room challenge, never either side's identity."""
    session = await lock_origin(db, challenge)
    return await verify_response(db, session, actor, challenge) if session is not None else None


async def bind_registration(actor: AgentCtx, up, tool: str, result: dict) -> None:
    """Pair only a successful, uncached reply from the local delegated Room transport."""
    import logging

    from vera_shared.db.engine import get_session
    from vera_shared.hub.names import tool_allowed
    from vera_shared.room.hub_pairing import begin, confirm

    issued = result.get("structuredContent")
    if (
        result.get("isError") or not isinstance(issued, dict) or issued.get("ok") is not True
        or not isinstance(issued.get("hub_delegated"), dict) or not isinstance(issued.get("instance"), str)
        or (up.project, up.slug) != ("vera", "room") or tool not in {"hello", "room_executor_register"}
        or up.transport != "http" or up.auth_kind != "bearer" or up.url.rstrip("/") != "http://mcp:8000/mcp"
        or type(actor.access_generation) is not int
    ):
        return
    delegation = issued["hub_delegated"]
    handle = issued["instance"]
    try:
        async with get_session() as db:
            challenge = await begin(db, actor.name, handle)
            proof = await respond(db, actor, challenge)
            if not proof or proof.access_generation != actor.access_generation:
                return
            agent = await db.get(HubAgentRow, actor.id)
            if not agent or agent.name != actor.name or not tool_allowed(
                agent.allow or (), up.project, up.slug, tool, actor=agent.name
            ):
                return
            # begin verified the returned handle against this authenticated principal.
            same_owner = delegation.get("principal") == agent.name
            current = type(delegation.get("epoch")) is int and delegation["epoch"] == proof.epoch
            if await confirm(db, actor.name, handle, proof, same_owner=same_owner, online=current):
                await db.commit()
    except Exception as exc:
        # Registration is committed. Never lose its newly rotated handle or log it.
        logging.getLogger(__name__).warning("Room binding skipped (%s)", type(exc).__name__)
