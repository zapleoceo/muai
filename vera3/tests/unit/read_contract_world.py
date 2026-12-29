"""Personal cards and incoming items under every kind of mark, for test_read_contract.py."""
from datetime import timedelta

from sqlalchemy import select
from test_open_pool import _join
from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room import messages, privacy, tasks
from vera_shared.timeutil import utc_naive_now

SECRET = "PRIVATE-TEXT"
PLAIN, HELD, OWN = "plain-card", "held-card", "plain-own"
# marked; no mark and a private project; items that disagree; a damaged reference; marked while held.
HIDDEN = ("marked-card", "unmarked-card", "mixed-card", "damaged-card", HELD)
# item id -> mark. 9 is undecided and 10 has no inbox row at all. 8 is cleared, the positive control.
ITEMS = {7: True, 8: False, 9: None}
CLOSED_EVENTS, OPEN_EVENT = (7, 9, 10), 8


async def _card(key, project, refs=()):
    await tasks.open_task(
        room="main", task_id=key, agent="office_dashboard", title="Plain" if key == PLAIN else SECRET,
        paths=None, project=project, next_action="Plain" if key == PLAIN else SECRET,
        refs=[{"kind": "event", "ref": ref} for ref in refs] or None)


async def build(db_session, actor: str, session: str) -> tuple[dict, dict[str, int]]:
    """The joined foreign executor and the message id of every hidden card."""
    now = utc_naive_now()
    joined = await _join(db_session, actor, session)
    async with db_session() as db:
        for ident in (*ITEMS, 10):
            db.add(EventRow(id=ident, source="telegram", source_event_id=str(ident), account="a",
                            content_text=f"{SECRET} {ident}" if ident != OPEN_EVENT else "cleared",
                            triage_status="done", occurred_at=now - timedelta(minutes=20 - ident),
                            metadata_={"chat_id": 7, "chat_type": "user"}))
        db.add_all(InboxItemRow(source_kind="event", source_ref=str(ident), status="new", personal=mark)
                   for ident, mark in ITEMS.items())
    await _card(PLAIN, "Vera")
    await _card("marked-card", "personal")
    await _card("unmarked-card", "family")
    await _card("mixed-card", "Vera", ("7", "8"))
    await _card("damaged-card", "Vera", ("007",))
    for key in (HELD, OWN):
        await tasks.claim(room="main", task_id=key, agent=actor, lease_seconds=600,
                          session=session, instance=joined["instance"])
    ids = {}
    for key in (PLAIN, *HIDDEN):
        sent, _ = await messages.post_message(
            room="main", message_id=f"m-{key}", task_id=key, from_agent="office_dashboard",
            body="plain note" if key == PLAIN else SECRET)
        ids[key] = sent["id"]
    async with db_session() as db:
        (await db.get(RoomTaskRow, ("main", "unmarked-card"))).personal = None
        for key in (PLAIN, *HIDDEN):
            row = await db.get(RoomTaskRow, ("main", key))
            if key != HELD:
                row.lease_holder, row.status = "codex", "in_progress"
                row.lease_until = now + timedelta(hours=1)
            db.add(RoomTaskEventRow(
                room="main", task_id=key, kind="qa_submitted", agent=row.lease_holder, at=now,
                fencing_token=row.fencing_token, text=SECRET if key != PLAIN else "Plain",
                data={"developer": row.lease_holder, "project": row.project, "repo": "muai",
                      "pr": 1, "sha": "a" * 40}))
    await privacy.mark_card(room="main", task_id=HELD, personal=True, agent="owner")
    ids.pop(PLAIN)
    return joined, ids


async def sits_at(db_session, joined: dict, computer: str) -> None:
    """The passport of this session names its computer."""
    ident = joined["instance"].partition("~")[0]
    async with db_session() as db:
        inst = await db.get(RoomLeaseInstanceRow, ident)
        db.add(OfficeExecutorRow(executor_id=ident, principal=inst.principal, runtime="test", machine="desktop",
                                 hardware={"name": computer}))


async def free_every_card(db_session) -> None:
    """Nobody holds anything, so the queue has every card to choose from."""
    async with db_session() as db:
        for row in await db.scalars(select(RoomTaskRow)):
            row.lease_holder = row.lease_until = row.holder_instance = None
            row.status, row.auto_pickup = "open", True
            row.priority = 3 if row.task_id == PLAIN else 1  # the hidden ones stand first in the queue
