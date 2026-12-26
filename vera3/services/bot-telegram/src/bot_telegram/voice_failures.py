"""Сообщения владельцу о голосовых поручениях, выполнить которые не вышло.

Каждое окончание даёт одно честное сообщение: живая задача или итог исполнителя
отменяют «Не смогла», рабочая тема даёт `JIRA_NOTICE` без цитаты."""
from __future__ import annotations

from vera_shared.room.jira_only import JIRA_NOTICE, JiraOnly
from vera_shared.room.office_report import task_link
from vera_shared.telegram_send import Send
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_commands import (
    get_command,
    mark_notified,
    pending_notifications,
)
from vera_shared.voice_help.hold import became_work
from vera_shared.voice_help.owner_notice import queue_notice
from vera_shared.voice_help.policy import about_it_step, help_room, in_work_window
from vera_shared.voice_help.queue_state import mark_escalated
from vera_shared.voice_help.room_intake import escalate
from vera_shared.voice_help.send_policy import MAX_RESULT_AGE

from bot_telegram.help_worker import ESCALATING, FAILED, failure_route
from bot_telegram.owner_notices import deliver_notices
from bot_telegram.voice_texts import failed_text


async def notify_failed(send: Send) -> int:
    """Сообщить владельцу о поручениях, выполнить которые не вышло. → сколько.

    Сообщение сначала записывается (`owner_notice`), потом команда отмечается: сбой отправки
    повторит `deliver_notices` с паузой, а не этот проход каждые две секунды.
    """
    now = utc_naive_now()
    for command_id, instruction, answered in await pending_notifications():
        if answered:
            # Ответ уже ушёл, а упало что-то после (запись события, finish).
            # «Не смогла» поверх полученного ответа — ложь владельцу.
            await mark_notified(command_id)
            continue
        row = await get_command(command_id)
        if row and row.task_id and await became_work(help_room(), row.task_id):
            await mark_notified(command_id)  # `track_help` скажет одну нейтральную строку
            continue
        if row and row.help_state is not None:
            route, _ = await failure_route(row)
            if route != FAILED:
                # A live task or an executor result supersedes the failed preliminary answer.
                if route == ESCALATING and row.help_state == "opened":
                    await escalate(task_id=row.task_id)
                    await mark_escalated(command_id, utc_naive_now())
                await mark_notified(command_id)
                continue
        if row and now - row.created_at > MAX_RESULT_AGE:
            await mark_notified(command_id)  # застряло у прежней версии: сутки спустя это уже не новость
            continue
        # Цитата и ссылка на карточку только там, где ничто не говорит о работе. Нет строки — тема неизвестна.
        work = about_it_step(instruction) or row is not None and row.error == JiraOnly.__name__  # см. `voice_step._reason`
        quoted = not work and row is not None and not in_work_window(row.source)
        text = JIRA_NOTICE if work else failed_text(instruction if quoted else "")
        if quoted and row.task_id:
            text += "\n" + task_link(row.task_id, help_room())
        await queue_notice(command_id, text, now)
        await mark_notified(command_id)
    return await deliver_notices(send, now)
