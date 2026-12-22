"""Release request for a pull request the broker executor opened.

One addressed Room request goes to the principal in OFFICE_BROKER_RELEASE_OWNER. That executor
claims the card, submits the PR to QA and merges it. Nothing here merges, claims or skips QA.
"""
from __future__ import annotations

import logging
import os

from vera_shared.db.engine import get_session
from vera_shared.office import pm_models
from vera_shared.room.messages import post_message
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

OWNER_ENV = "OFFICE_BROKER_RELEASE_OWNER"


def release_owner(raw: str | None = None) -> str | None:
    """Room principal, or None. Another broker executor cannot own a release."""
    name = (raw if raw is not None else os.environ.get(OWNER_ENV, "")).strip()
    return name if name and len(name) <= 64 and not name.startswith("broker-") else None


async def owner_live(owner: str) -> bool:
    async with get_session() as s:
        known = await pm_models.profiles(s, utc_naive_now())
    return any(principal == owner for principal, _, _ in known.values())


async def request_release(*, sender: str, room: str, task_id: str, run_id: int, fencing: int,
                          pr_url: str, sha: str | None) -> str:
    """Line for the card. The message id is fixed per run, so a repeat never posts twice."""
    owner = release_owner()
    if owner is None:
        return f"Выпуск никому не передан: {OWNER_ENV} не задан"
    try:
        if not await owner_live(owner):
            return f"Выпуск никому не передан: {owner} сейчас не на связи"
        await post_message(
            room=room, message_id=f"office-release:{run_id}:{fencing}", from_agent=sender,
            to_agent=owner, task_id=task_id, status="request",
            body=f"Запрос на выпуск. Карточка {task_id}, PR {pr_url}, SHA {sha or 'неизвестен'}. "
                 "Возьми карточку через room_task_claim, сдай PR в ОТК через room_task_qa_submit "
                 "и сливай только после вердикта.")
    except Exception as exc:  # the finished run must still reach its release
        log.warning("release request of broker run %s: %s", run_id, type(exc).__name__)
        return f"Запрос на выпуск для {owner} не подтверждён ({type(exc).__name__})"
    return f"Запрос на выпуск отправлен: {owner}"
