"""Who may join the common pool for ordinary work without a name in the fixed directory."""

from __future__ import annotations

from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_presence
from vera_shared.room import office_rules

PROJECTS = frozenset({"office", "vera", "muai", "academy"})
PRINCIPALS = frozenset({"claude", "claude-duet", "codex", "dot"})
_SERVICE_NAMES = ("pm_", "acer_inbox", "server_")


def covers(project: str | None, task_id: str) -> bool:
    """Cards made from an incoming message keep their own recipients."""
    return (project or "").casefold() in PROJECTS and not task_id.startswith("vera-inbox-")


def admits(instance: Instance | None, principal: str, label: str) -> bool:
    """Current rules and a private passport, both confirmed in this registration epoch.

    The caller checks listening, project access, pauses, limits and load."""
    if not instance or principal not in PRINCIPALS or label.casefold().startswith(_SERVICE_NAMES):
        return False
    info = instance.client_info or {}
    poll = info.get(pm_presence.POLL_KEY)
    return (info.get("session") == label
            and info.get("rules_epoch") == instance.epoch
            and info.get("rules_version") == office_rules.VERSION
            and info.get("rules_digest") == office_rules.DIGEST
            and isinstance(poll, dict) and poll.get("epoch") == instance.epoch
            and poll.get("reported") is True)
