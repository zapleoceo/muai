"""Authenticated recipient acknowledgment, never an auto-ACK from the sender."""
from __future__ import annotations

from typing import Literal

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow as Msg
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.room.handoff import HandoffError
from vera_shared.room.messages import add_message
from vera_shared.room.tasks import _unconfirmed_voice
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for
from vera_shared.voice_help.policy import (
    AGENT,
    ESCALATE_TO,
    VOICE_FALLBACK_REF,
    VOICE_FALLBACK_TO,
    can_fallback_public_voice,
    help_room,
    source_trusted,
    voice_dispatch_id,
)

State = Literal["waiting_for_dispatch", "waiting_for_offer", "offered", "already_taken",
                "already_completed", "not_runnable"]


async def receive_state(*, room: str, task_id: str, actor: str) -> State:
    if room != help_room() or actor not in {ESCALATE_TO, VOICE_FALLBACK_TO} or not task_id.startswith("help-vc-"):
        raise HandoffError("not an eligible addressed voice task")
    command_id = task_id.removeprefix("help-")
    async with get_session() as s:
        task = await s.get(RoomTaskRow, (room, task_id), with_for_update=True)
        if (not task or task.created_by != AGENT or _unconfirmed_voice(task.refs)
                or [r.get("ref") for r in task.refs or [] if r.get("kind") == "voice_command"]
                != [command_id] or await attestation_for(s, room, task_id)):
            raise HandoffError("not an eligible addressed voice task")
        cmd = await s.get(VoiceCommandRow, command_id)
        if not cmd or not source_trusted(cmd.confidence, cmd.source):
            raise HandoffError("voice origin not confirmed")
        if cmd.task_id is None:
            return "waiting_for_dispatch"  # ready hook can lead the inbox/queue commit
        if cmd.task_id != task_id:
            raise HandoffError("voice command is not linked to this task")
        fallback = any(r.get("ref") == VOICE_FALLBACK_REF for r in task.refs or [])
        if actor == VOICE_FALLBACK_TO and (not fallback or cmd.kind != "command" or not can_fallback_public_voice(
                instruction=cmd.instruction, confidence=cmd.confidence, source=cmd.source,
                refs=task.refs, command_id=command_id)):
            raise HandoffError("not an eligible addressed voice fallback")
        if actor == ESCALATE_TO and fallback:
            return "not_runnable"  # the old primary callback may arrive after routing switched
        if task.status == "done":
            return "already_completed"  # work ended; not evidence of owner delivery
        if task.status not in {"open", "in_progress"} or task.recovery_hold:
            return "not_runnable"
        if task.lease_holder == actor:
            if not task.lease_until or task.lease_until <= utc_naive_now():
                return "not_runnable"
            return "already_taken"  # never hand a duplicate wake the original run's fence
        if task.lease_holder not in (None, AGENT) or task.pending_handoff_to not in (None, actor):
            raise HandoffError("task is routed elsewhere")
        if task.lease_holder != AGENT or not task.lease_until or task.lease_until <= utc_naive_now():
            return "waiting_for_dispatch"
        dispatch = voice_dispatch_id(task_id, fallback=fallback)
        if not await s.scalar(select(Msg.id).where(
                Msg.room == room, Msg.task_id == task_id, Msg.status == "request",
                Msg.message_id == dispatch, Msg.from_agent == AGENT, Msg.to_agent == actor)):
            return "waiting_for_dispatch"
        if not await s.scalar(select(Msg.id).where(
                Msg.room == room, Msg.task_id == task_id, Msg.status == "ack",
                Msg.in_reply_to == dispatch, Msg.from_agent == actor).limit(1)):
            await add_message(s, room=room, message_id=f"received-{dispatch}", from_agent=actor,
                              to_agent=AGENT, task_id=task_id, status="ack", in_reply_to=dispatch,
                              body="Получил поручение.")
        return "offered" if task.pending_handoff_to == actor else "waiting_for_offer"
