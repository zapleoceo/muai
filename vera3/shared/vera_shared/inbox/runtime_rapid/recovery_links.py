"""In-session links that prevent replay from overwriting an existing outcome."""
from __future__ import annotations

from sqlalchemy import cast, or_, select
from sqlalchemy.dialects.postgresql import JSONB

from vera_shared.db.models_inbox import InboxItemRow as Mirror
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room


def protected(key):
    # Never overwrite a financial posting, owner's resolution, or an existing assignment.
    return select(Mirror.id).where(
        Mirror.source_kind == "event", Mirror.source_ref == key,
        or_(Mirror.tx_id.is_not(None), Mirror.task_id.is_not(None), Mirror.owner_action_id.is_not(None),
            Mirror.status == "closed", Mirror.reaction.in_(("to_finance", "expected")))).exists()


async def _linked(db, event_id: int) -> bool:
    return bool(await _linked_ids(db, {event_id}))


async def _linked_ids(db, ids: set[int]) -> set[int]:
    """The inputs that a card names by its key or by a reference, whatever the state of the card."""
    if not ids:
        return set()
    keys = {f"vera-inbox-{ident}": ident for ident in ids}
    query = select(Task.task_id, Task.refs).where(Task.room == office_room())
    if db.get_bind().dialect.name == "postgresql":
        query = query.where(or_(Task.task_id.in_(keys), cast(Task.refs, JSONB).contains([{"kind": "event"}])))
    wanted, found = {str(ident): ident for ident in ids}, set()
    for task, refs in await db.execute(query):
        named = {str(ref.get("ref")) for ref in refs or [] if isinstance(ref, dict) and ref.get("kind") == "event"}
        found.update(wanted[ref] for ref in named & wanted.keys())
        if task in keys:
            found.add(keys[task])
    return found
