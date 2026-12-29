"""Сообщения владельцу о серверных исполнителях: пауза, остановленная карточка, пустая заявка.

В тексте только код и постоянное пояснение: ответ брокера может содержать чужие данные."""
from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import date, datetime
from hashlib import sha256

from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_progress import QUOTA_EXHAUSTED
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder
from vera_shared.room.messages import already_posted, post_message

log = logging.getLogger(__name__)

ALERT_TO = "dot"
#: столько карточек сводка называет поимённо
NAMED_CARDS = 20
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
    "cli_killed": "процесс исполнителя убит посреди прогона, вероятно не хватило памяти",
    "workspace_sync_failed": "рабочий каталог проекта не обновился",
    "workspace_lost": "рабочий каталог прогона пропал",
    "workspace_busy": "рабочий каталог проекта занят, хотя брокер назвал его свободным",
    "submit_not_allowed": "брокер запретил запуск: ключ Офиса, профиль или модель исполнителя",
    "submit_no_repo": "брокер не принял задание или проект",
    "policy_unavailable": "у карточки не определён проект или исполнитель",
}


def alert_id(code: str, sender: str, now: datetime, about: str = "") -> str:
    """Одно сообщение в сутки на причину, исполнителя и проект."""
    where = f"{sender}:{about}" if about else sender
    return f"broker-alert:{code}:{where}:{now:%Y-%m-%d}"


async def post_alert(message_id: str, sender: str, body: str, *, room: str = ACCESS_ROOM,
                     task_id: str | None = None, recipient: str = ALERT_TO) -> bool:
    """False — сообщения нет. Из-за него такт прогонов не останавливается."""
    try:
        if not await already_posted(room, message_id):
            await post_message(room=room, message_id=message_id, from_agent=sender,
                               to_agent=recipient, task_id=task_id,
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
    fate = ("Свободную карточку может взять другой допущенный исполнитель."
            if code == QUOTA_EXHAUSTED else
            "Карточка и другие ждут, их не нужно перевыдавать.")
    await post_alert(
        alert_id(code, who.principal, now, project), who.principal,
        f"Исполнитель брокера остановился: {_WHY.get(code, 'ошибка на стороне брокера')} "
        f"(код {code}). На паузе {paused}, до {until:%d.%m %H:%M} UTC. Карточка {run.task_id}. "
        f"{fate} Об этой причине сегодня больше не напишу.",
        room=run.room, task_id=run.task_id)


async def alert_quota_cycle(who: LeaseHolder, run: ActiveRun, returns: int) -> None:
    """Один запрос каждому куратору на карточку, даже если сброс снова неверный."""
    card = sha256(f"{run.room}/{run.task_id}".encode()).hexdigest()[:32]
    for recipient in (ALERT_TO, "claude-duet"):
        await post_alert(
            f"broker-quota-cycle:{card}:{recipient}", who.principal,
            f"Карточка {run.task_id}: уже {returns} начатых прогонов вернулись из-за лимита "
            "подписки. Проверьте сброс и пригодный аккаунт; карточка остаётся в обычном "
            "подборе без блокировки, пауза относится к исполнителю.",
            room=run.room, task_id=run.task_id, recipient=recipient)


async def alert_stopped(who: LeaseHolder, run: ActiveRun, code: str, faults: int) -> None:
    """Предел сбоев сервера: дальше карточку вернёт только человек."""
    # у отказа в постановке номера прогона нет, а ключ у каждой попытки свой
    which = run.run_id or sha256(run.key.encode()).hexdigest()[:32]
    await post_alert(
        f"broker-stop:{which}", who.principal,
        f"Карточка {run.task_id} остановлена: попыток, сорвавшихся не из-за неё, — {faults}, "
        f"последняя причина: {_WHY.get(code, 'ошибка на стороне брокера')} (код {code}). Сама она "
        "больше не предлагается. Когда причина устранена, верните её кнопкой «Продолжить».",
        room=run.room, task_id=run.task_id)


async def alert_refused(who: LeaseHolder, room: str, task_id: str, project: str, code: str,
                        now: datetime, until: datetime | None, *, run_open: bool) -> None:
    """Прогон не поставлен. until — конец паузы исполнителя после 403, такая карточка вернётся
    сама. run_open — прежний прогон не закрыт: до этого карточку не взять и вручную."""
    if run_open:
        fate = ("Она остановлена: прежний прогон не закрыт, и отдать её пока нельзя. Сначала "
                "сверьте его у брокера и нажмите на странице карточки «Прогон сверен, закрыть», "
                "потом отдайте карточку.")
    elif until:
        fate = ("Она вернётся в подбор сама, а после нескольких таких сбоев остановится до "
                "решения человека.")
    else:
        fate = ("Сама она ему больше не предлагается, причина в её заметке. После исправления "
                "отдайте карточку вручную.")
    others = (f"Исполнитель на паузе до {until:%d.%m %H:%M} UTC, потом попробует ещё одну."
              if until else f"Другие карточки проекта {project or 'без ключа'} застрянут так же.")
    await post_alert(
        alert_id(code, who.principal, now, "" if until else project), who.principal,
        f"{who.principal} не начал карточку {task_id}: {_WHY[code]} (код {code}). {fate} "
        f"{others} Об этой причине сегодня больше не напишу.",
        room=room, task_id=task_id)


async def alert_gave_up(sender: str, room: str, day: date, task_ids: Sequence[str]) -> None:
    """Сводка за день (UTC): автоподбор этих карточек остановлен."""
    more = len(task_ids) - NAMED_CARDS
    names = ", ".join(f"«{task_id}»" for task_id in task_ids[:NAMED_CARDS])
    await post_alert(
        f"broker-giveup:{day:%Y-%m-%d}", sender,
        f"Автоподбор исполнителя брокера за {day:%d.%m} UTC остановлен, карточек — "
        f"{len(task_ids)}: {names}{f' и ещё {more}' if more > 0 else ''}. Сами они больше не "
        "предлагаются, их берут вручную. Причина — в заметке каждой карточки.", room=room)
