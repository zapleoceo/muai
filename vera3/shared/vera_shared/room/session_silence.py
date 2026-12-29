"""Условия SQL: сессия молчит и ничего не держит. Общие для удаления регистраций и перехода имени."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import and_, exists, func

from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.absence import not_writing_since
from vera_shared.office.live_signal import beat_column
from vera_shared.room.forgotten_cards import FINAL, held_by
from vera_shared.room.lease_keys import SESSION_KEY
from vera_shared.room.personal import rights_names


def _held() -> Any:
    return held_by(Instance.instance_id, Instance.principal,
                   func.lower(Instance.client_info[SESSION_KEY].as_string()))


def _quiet_since(cut: datetime) -> Any:
    return and_(
        Instance.last_seen_at < cut,
        beat_column() < cut.isoformat(),  # программа жива: долгая работа без вызовов Офиса не молчание
        ~exists().where(Reg.executor_id == Instance.instance_id, Reg.last_seen_at >= cut),
        ~exists().where(_held(), Task.lease_until >= cut),
        not_writing_since(cut))  # старый клиент пишет в Room без instance, и время его записи не двигается


def _allowed(now: datetime) -> Any:
    """Живой офер и предложенная другому карточка держат запись, пока на них не ответят."""
    name = func.lower(func.coalesce(Instance.client_info[SESSION_KEY].as_string(), ""))
    return and_(
        name.not_in(sorted(rights_names())),
        ~exists().where(Reg.executor_id == Instance.instance_id, Reg.status == "disabled"),
        ~exists().where(Offer.executor_id == Instance.instance_id, Offer.state == "sent", Offer.expires_at > now),
        ~exists().where(Task.pending_handoff_to.is_not(None), Task.status.not_in(FINAL), _held()))
