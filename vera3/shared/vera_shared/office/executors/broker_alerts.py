"""Сообщения владельцу о серверных исполнителях: пауза, остановленная карточка, пустая заявка.

В тексте только код и постоянное пояснение: ответ брокера может содержать чужие данные."""
from __future__ import annotations

import logging
from datetime import datetime

from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_progress import QUOTA_EXHAUSTED
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder
from vera_shared.room.messages import already_posted, post_message

log = logging.getLogger(__name__)

ALERT_TO = "dot"
_WHY = {
    QUOTA_EXHAUSTED: "лимит подписки исчерпан",
    "workspace_disk_full": "на диске сервера брокера кончилось место",
    "sandbox_unavailable": "песочница исполнителя не запускается",
    "account_unavailable": "аккаунт подписки недоступен",
    "auth_failed": "вход в аккаунт подписки не прошёл",
    "model_unavailable": "модель исполнителя недоступна этому аккаунту",
    "billing_mode_refused": "брокер не подтвердил работу по подписке",
    "settings_refused": "брокер отверг настройки агента в каталоге проекта",
    "worker_lost": "воркер брокера пропал посреди прогона",
    "workspace_sync_failed": "рабочий каталог проекта не обновился",
    "workspace_lost": "рабочий каталог прогона пропал",
}


def alert_id(code: str, sender: str, now: datetime, about: str = "") -> str:
    """Одно сообщение в сутки на причину, исполнителя и проект."""
    where = f"{sender}:{about}" if about else sender
    return f"broker-alert:{code}:{where}:{now:%Y-%m-%d}"


async def post_alert(message_id: str, sender: str, body: str, *, room: str = ACCESS_ROOM,
                     task_id: str | None = None) -> bool:
    """False — сообщения нет. Из-за него такт прогонов не останавливается."""
    try:
        if not await already_posted(room, message_id):
            await post_message(room=room, message_id=message_id, from_agent=sender,
                               to_agent=ALERT_TO, task_id=task_id,
                               status="request" if task_id else "info", body=body)
    except Exception as exc:
        log.warning("alert %s not posted: %s", message_id, type(exc).__name__)
        return False
    return True


async def alert_pause(who: LeaseHolder, run: ActiveRun, code: str, until: datetime,
                      now: datetime, project: str = "") -> None:
    """project — на паузе только он, а не весь исполнитель."""
    paused = (f"проект {project} у {who.principal}" if project
              else f"исполнитель {who.principal}")
    log.warning("%s: paused until %s after run %s: %s %s", who.principal, f"{until:%d.%m %H:%M}Z",
                run.run_id, code, project)
    await post_alert(
        alert_id(code, who.principal, now, project), who.principal,
        f"Исполнитель брокера остановился: {_WHY.get(code, 'ошибка на стороне брокера')} "
        f"(код {code}). На паузе {paused}, до {until:%d.%m %H:%M} UTC. Карточка {run.task_id} и "
        "другие ждут, их не нужно перевыдавать. Об этой причине сегодня больше не напишу.",
        room=run.room, task_id=run.task_id)


async def alert_stopped(who: LeaseHolder, run: ActiveRun, code: str, faults: int) -> None:
    """Предел сбоев на карточку: дальше её вернёт только человек."""
    await post_alert(
        f"broker-stop:{run.run_id}", who.principal,
        f"Карточка {run.task_id} остановлена: сбой сервера брокера {faults} раза, последний — "
        f"{_WHY.get(code, 'ошибка на стороне брокера')} (код {code}). Сама она больше не "
        "предлагается. После исправления сервера верните её кнопкой «Продолжить».",
        room=run.room, task_id=run.task_id)
