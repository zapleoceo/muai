"""Supervise evidence and progress independently from distributing work."""

from __future__ import annotations

from typing import Any

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room.attention import Attention
from vera_shared.room.personal import is_personal
from vera_shared.room.release_wait import release_reason, release_ref

ACCEPT = ("Сверь результат на выпущенной версии с критериями карточки и требуемой приёмкой. "
          "При подтверждении обеспечь закрытие с доказательством. Иначе укажи, что осталось, "
          "исполнителя, препятствие и срок следующей проверки.")
PROGRESS = ("Проверь фактический результат и связь с исполнителем. Зафиксируй оставшийся шаг, "
            "кто его выполняет и когда проверишь результат. Не запускай повторную выдачу.")


def supervise(row: RoomTaskRow, label: Attention, prior: dict[str, Any]) -> bool:
    """Use only current release evidence. A request for acceptance never authorizes completion."""
    own_queue = is_self_pickup(row.project)
    if own_queue and (is_personal(row) or row.pending_handoff_to or row.waiting_decision_owner
                      or label.state == "answered"):
        return False
    if evidence := prior.get("release"):
        data, at, fence = evidence
        reason = row.waiting_reason or ""
        # Match the actual stage written by the GitHub reader, not a PR mentioned in prose.
        if (fence == row.fencing_token and data.get("merge_sha") and data.get("deploy_run")
                and data.get("stage") == "выкладка подтверждена, ждёт приёмки"
                and release_reason(reason, data["stage"]) == reason
                and (ref := release_ref(row)) and ref.url == data.get("pr")
                and (not prior.get("stage_at") or prior["stage_at"] < at)):
            prior.update(stage="release_check", stage_at=at)
    if not own_queue:
        return True
    # Free work in these projects never goes through the old assignment or reminder paths.
    return bool(prior.get("stage_at") or row.status == "in_progress" and row.lease_holder
                and label.state in ("in_progress", "stale_progress") and not row.waiting_reason)
