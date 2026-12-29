"""Supervise evidence and progress independently from distributing work."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.self_pickup import is_self_pickup
from vera_shared.room import qa, qa_release
from vera_shared.room.attention import Attention
from vera_shared.room.personal import is_personal
from vera_shared.room.release_wait import release_reason, release_ref

CLOSE = ("Сверь результат на выпущенной версии с критериями карточки и требуемой приёмкой. "
          "Подтверди точный целевой SHA, обязательные CI и ОТК, выкладку и все технические критерии. "
          "Одного CD недостаточно даже без ссылки на PR. При нехватке подтверждений не закрывай, "
          "назначь следующий шаг с исполнителем и сроком. Иначе закрой с доказательствами. "
          "Не жди письма, запуска или отзыва, если это лишь наблюдение или владелец явно "
          "перенёс проверку на прод.")
ACCEPT = CLOSE + " Отметь непроверенный сценарий в итоге, при сбое открой новую карточку."
DEPLOYED = "выкладка подтверждена, ждёт приёмки"
PROGRESS = ("Проверь фактический результат и связь с исполнителем. Зафиксируй оставшийся шаг, "
            "кто его выполняет и когда проверишь результат. Не запускай повторную выдачу.")


def deployment_hint(row: RoomTaskRow) -> bool:
    """Only admit candidates to evidence lookup. The text alone cannot trigger acceptance."""
    reason = row.waiting_reason or ""
    return release_reason(reason, DEPLOYED) == reason and release_ref(row) is not None


async def current_delivery(db: AsyncSession, row: RoomTaskRow) -> bool:
    """Under the card lock, apply the same return-to-work rule as final acceptance."""
    event = await qa.latest(db, row)
    return bool(event and event.kind == "qa_deployed" and (event.data or {}).get("project") == row.project
                and not await qa_release._back_for_rework(db, row, event))


def supervise(row: RoomTaskRow, label: Attention, prior: dict[str, Any]) -> bool:
    """Use only current release evidence. A request for acceptance never authorizes completion."""
    own_queue = is_self_pickup(row.project)
    if label.state == "paused" or own_queue and (is_personal(row)
                                                or row.waiting_decision_owner or label.state == "answered"):
        return False
    if own_queue and row.pending_handoff_to:
        # Only a live offer can be followed up. Never wake paused work or disturb a QA stage.
        return bool(label.state == "handoff_pending" and not row.waiting_reason and not row.waiting_until
                    and not prior.get("stage_at") and not prior.get("release"))
    if is_personal(row) and label.state == "in_progress" and not row.next_checkpoint_at:
        return False
    if not prior.get("stage_at") and prior.get("stage") == "release_check":
        # An earlier reminder on its own is never evidence of a deployment.
        prior.pop("stage")
    if not prior.get("stage_at") and (evidence := prior.get("release")):
        data, at, fence = evidence
        reason = row.waiting_reason or ""
        # Match the actual stage written by the GitHub reader, not a PR mentioned in prose.
        if (fence == row.fencing_token and data.get("merge_sha") and data.get("deploy_run")
                and data.get("stage") == DEPLOYED
                and release_reason(reason, data["stage"]) == reason
                and (ref := release_ref(row)) and ref.url == data.get("pr")):
            prior.update(stage="release_check", stage_at=at)
    if not own_queue:
        return True
    if prior.get("stage") == "qa_rejected":
        # The normal queue owns returned work. A later claim starts its own progress clock.
        if row.status == "open" or not row.lease_holder:
            return False
        if row.fencing_token != prior.get("review_fence"):
            prior.pop("stage_at", None)
            prior.pop("stage", None)
    # Expired explicit waits that recovery could not unblock need a decision, not a second offer.
    # _due still honours a future deadline and the ordinary grace period for work in progress.
    return bool(prior.get("stage_at") or row.waiting_until
                or row.status == "in_progress" and row.lease_holder
                and label.state in ("in_progress", "stale_progress") and not row.waiting_reason)
