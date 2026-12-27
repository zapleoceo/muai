"""Release request for a pull request the broker executor opened.

One addressed Room request goes to the principal in OFFICE_BROKER_RELEASE_OWNER, after the card is
released: before that the owner could not claim it. That executor claims the card, submits the PR to
QA and merges it. Nothing here merges, claims or skips QA.
"""
from __future__ import annotations

import logging

from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.office import pm_executor_profiles
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.routing import policy_repo
from vera_shared.room.messages import post_message
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_store import _locked
from vera_shared.room.transitions import DEVICE, SESSION, drop_lease
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

OWNER_ENV = "OFFICE_BROKER_RELEASE_OWNER"
MAX_NOTE = 4000


def release_owner(raw: str | None = None) -> str | None:
    """Room principal, or None. Another broker executor cannot own a release."""
    name = (raw if raw is not None else flags.text(OWNER_ENV)).strip()
    return name if name and len(name) <= 64 and not name.startswith("broker-") else None


async def owner_live(owner: str) -> bool:
    async with get_session() as s:
        known = await pm_executor_profiles.profiles(s, utc_naive_now())
    return any(principal == owner for principal, _, _ in known.values())


async def _owner_allowed(owner: str, project: str) -> bool:
    async with get_session() as s:
        grant = await policy_repo.current_grant(s, ACCESS_ROOM, project)
        return owner in policy_repo.principals_of(grant)


async def release_target(project: str) -> tuple[str | None, str]:
    """(who gets the request, line for the card); None when nobody can take the release."""
    owner = release_owner()
    if owner is None:
        return None, f"Выпуск никому не передан: {OWNER_ENV} не задан"
    try:
        if not await _owner_allowed(owner, project):
            return None, f"Выпуск никому не передан: у {owner} нет допуска к проекту {project}"
        if not await owner_live(owner):
            return None, f"Выпуск никому не передан: {owner} сейчас не на связи"
    except Exception as exc:  # the finished run must still reach its release
        log.warning("release owner check: %s", type(exc).__name__)
        return None, f"Выпуск никому не передан: проверить {owner} не удалось"
    return owner, f"Запрос на выпуск получит {owner} после освобождения карточки"


async def request_release(*, owner: str, sender: str, room: str, task_id: str, run_id: int,
                          pr_url: str, sha: str | None, notice: str | None = None) -> bool:
    """The message id is fixed per run, so a repeat never posts twice."""
    first = f" {notice}." if notice else ""
    try:
        await post_message(
            room=room, message_id=f"office-release:{run_id}", from_agent=sender,
            to_agent=owner, task_id=task_id, status="request",
            body=f"Запрос на выпуск. Карточка {task_id}, PR {pr_url}, SHA {sha or 'неизвестен'}."
                 f"{first} Возьми карточку через room_task_claim, сдай PR в ОТК через "
                 "room_task_qa_submit и сливай только после вердикта. Нужна доработка: верни "
                 "карточку в очередь (status=open) с заметкой «Возврат на доработку: …» и замечаниями.")
    except Exception as exc:
        log.warning("release request of broker run %s: %s", run_id, type(exc).__name__)
        await _say_unsent(room, task_id, f"Запрос на выпуск для {owner} не подтверждён")
        return False
    await _name_next(room, task_id, owner)
    return True


async def _name_next(room: str, task_id: str, owner: str) -> None:
    """The release is asked of `owner`: the card names them, not the author. A taken card names its holder."""
    try:
        async with get_session() as s:
            row = await _locked(s, room, task_id)
            if row is not None and row.lease_holder is None:
                row.responsible = owner
                drop_lease(row, (*SESSION, *DEVICE))  # the author no longer goes on with it
                await s.commit()
    except Exception as exc:
        log.warning("release name of %s not written: %s", task_id, type(exc).__name__)


async def _say_unsent(room: str, task_id: str, line: str) -> None:
    """The lease is gone, so the line goes in only while the card is still free and blocked."""
    try:
        async with get_session() as s:
            row = await _locked(s, room, task_id)
            if row is None or row.status != "blocked" or row.lease_holder is not None:
                return
            row.note = f"{line}. {row.note or ''}"[:MAX_NOTE]
            await record_event(s, room=room, task_id=task_id, kind="metadata_updated",
                               source_kind=SERVICE, text=line, data={"action": "release_unsent"})
            await s.commit()
    except Exception as exc:
        log.warning("release line of %s not written: %s", task_id, type(exc).__name__)
