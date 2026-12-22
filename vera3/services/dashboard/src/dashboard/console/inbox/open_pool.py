"""Which sessions may join the common pool without a name in the fixed directory."""

from __future__ import annotations

from datetime import datetime

from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_presence
from vera_shared.office.intake_common import office_room
from vera_shared.room import office_rules

PRINCIPALS = frozenset({"claude", "claude-duet", "codex", "dot"})
_SERVICE_NAMES = ("pm_", "acer_inbox", "server_")


def admits(instance: Instance | None, principal: str, label: str, now: datetime) -> bool:
    """Consent to pool work, current rules and a private passport, all in this registration epoch.

    The caller checks project access, pauses, limits and load. Cards are checked by common_pool."""
    if not instance or principal not in PRINCIPALS or label.casefold().startswith(_SERVICE_NAMES):
        return False
    info = instance.client_info or {}
    poll = info.get(pm_presence.POLL_KEY)
    return (info.get("session") == label
            and pm_presence.pool_ready(info, instance.epoch, office_room(), now)
            and info.get("rules_epoch") == instance.epoch
            and info.get("rules_version") == office_rules.VERSION
            and info.get("rules_digest") == office_rules.DIGEST
            and isinstance(poll, dict) and poll.get("epoch") == instance.epoch
            and poll.get("reported") is True)
