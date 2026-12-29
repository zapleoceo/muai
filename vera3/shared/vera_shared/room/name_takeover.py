"""Имя сессии, которая молчит дольше суток, переходит новой сессии той же учётки.

Имена с правами на личное так не переходят: под учёткой DOT работают и разработчики, поэтому такое имя освобождает
только владелец в Пульте (session_release)."""
from __future__ import annotations

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import personal_keepers
from vera_shared.office.absence import ABSENT_AFTER
from vera_shared.room.lease_keys import RECOVERY_KEY, SESSION_KEY
from vera_shared.room.lease_names import NAME_FREED
from vera_shared.room.personal import rights_names
from vera_shared.room.session_silence import _allowed, _quiet_since
from vera_shared.timeutil import utc_naive_now


async def free_silent(s: AsyncSession, holder: str, name: str) -> bool:
    """Снять имя с молчащей записи. Живая аренда, офер, передача и запрет владельца держат его.

    Замок имени уже у вызвавшего. Обычный порядок замков обратный, поэтому занятую строку не ждём."""
    await personal_keepers.refresh(s)
    if name.casefold() in rights_names():
        return False
    now = utc_naive_now()
    row = await s.scalar(select(Instance).where(
        Instance.instance_id == holder, and_(_allowed(now), _quiet_since(now - ABSENT_AFTER)),
    ).with_for_update(skip_locked=True).execution_options(populate_existing=True))
    if row is None:
        return False
    # Ключ не отзывается: им может войти та же программа, которая потеряла handle.
    row.client_info = {k: v for k, v in (row.client_info or {}).items() if k not in (SESSION_KEY, RECOVERY_KEY)}
    s.add(Item(kind=NAME_FREED, id=f"{row.instance_id}:{row.epoch}:{now:%Y%m%d%H%M%S%f}", body={
        "at": now.isoformat(), "by": "silence", "instance_id": row.instance_id, "epoch": row.epoch,
        "principal": row.principal, "session": name, "label": row.label}))
    row.label = None
    await s.flush()
    return True
