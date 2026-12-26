"""The journal of the owner's manual edits and approvals of nightly proposals: metadata and topics only."""
from __future__ import annotations

from contextvars import ContextVar
from uuid import uuid4

from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office.intake_common import office_room
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.timeutil import utc_naive_now

from dashboard.console.prompt_feedback_rows import ACCEPTED, _topics
from dashboard.console.studio_team import state

JOURNAL = "prompt_feedback"
AUTOMATIC: ContextVar[bool] = ContextVar("automatic_prompt_edit", default=False)


async def note_edit(kind: str, *, agent="dispatcher", project=None, text="", revert=False, event_id=None):
    """Called only at authenticated interactive write paths, never by the prompt runtime."""
    if AUTOMATIC.get() or VIA_MCP.get() or agent == "nightly-analyst":
        return
    key = uuid4().hex
    if kind == "create_task":
        key = f"task-{event_id}"
        if await state.find(JOURNAL, key):
            return
    await state.put(JOURNAL, key, {
        "at": utc_naive_now().isoformat(), "room": office_room(), "kind": kind,
        "project": inbox_project_key(project), "agent": agent, "event_id": event_id,
        "topics": _topics(text), "revert": revert,
    })


def _prompt_owner(key: str) -> tuple[str, str | None]:
    """Agent and project of a catalog key, without reading the prompt."""
    scope, _, rest = key.partition(":")
    if scope == "project":
        return "dispatcher", rest
    service, _, name = rest.partition(":")
    if scope in ("tool", "role") and service == "sniffer":
        return "sniffer", None
    return (name if scope in ("tool", "role") and name else "dispatcher"), None


async def note_accepted(proposal: dict, *, edited: bool) -> None:
    """The owner's approval of a nightly proposal. Its save runs as AUTOMATIC, so note_edit stays silent."""
    if VIA_MCP.get():
        return
    key = "accepted-" + proposal["id"]
    if await state.find(JOURNAL, key):
        return
    agent, project = _prompt_owner(proposal["key"])
    await state.put(JOURNAL, key, {
        "at": utc_naive_now().isoformat(), "room": office_room(), "kind": ACCEPTED,
        "project": inbox_project_key(project), "agent": agent, "event_id": None,
        "topics": _topics(proposal.get("reason") or ""), "revert": False, "edited": edited,
    })
