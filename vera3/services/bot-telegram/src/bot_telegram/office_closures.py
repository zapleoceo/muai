"""Как владелец видит закрытия: своё поручение отдельно, остальные только в Пульте, сбой поручения сразу."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from html import escape

from vera_shared.room import office_closures
from vera_shared.room.office_closures import Card
from vera_shared.room.office_report import task_link
from vera_shared.room.stall_rules import short
from vera_shared.timeutil import utc_naive_now

from bot_telegram.message_style import card as styled
from bot_telegram.message_style import link
from bot_telegram.office_links import result_body

log = logging.getLogger(__name__)
PASS_S = 10
LINE = 140
STOPPED = {"blocked": "Поручение остановилось: исполнитель не может продолжить",
           "cancelled": "Поручение отменено, работа не сделана"}
NEXT = {"blocked": "Что сделать: проверьте причину. Офис продолжит, когда препятствие будет снято.",
        "cancelled": "Что сделать: если поручение ещё нужно, откройте карточку и уточните дальнейший шаг."}


def _open(card: Card) -> str:
    return link("Открыть в Пульте", task_link(card.task_id))


def done_html(card: Card) -> str:
    if card.verification:
        if not card.words:
            return f"Проверка завершилась без ответа. {_open(card)}"
        html, plain = result_body(card.words)
        if len(plain) > 4000:
            return "✅ " + escape(plain[:3900], quote=False) + "…\n\n" + _open(card)
        return "✅ " + html
    words = result_body(card.words)[0] if card.authored else escape(card.words, quote=False)
    return (f"{styled('Ваше поручение выполнено')}\n\n{words}\n\nДействий от вас не требуется."
            f"\n\n{link('Результат в Пульте', task_link(card.task_id))}")


def failed_html(card: Card, kind: str) -> str:
    return (f"{styled(STOPPED[kind], blocks=[short(card.words, LINE),
                  'Причина: ' + card.reason if card.reason else 'Причину исполнитель не записал.', NEXT[kind]])}"
            f"\n\n{_open(card)}")


async def pass_once(since: datetime | None, now: datetime) -> None:
    steps: list[Callable[[], Awaitable[int]]] = [lambda: office_closures.post_failures(now, failed_html)]
    if since is not None:
        steps.append(lambda: office_closures.sort_closures(since, now, done_html))
    for step in steps:
        try:
            await step()
        except Exception as exc:  # the other steps go on, this one is tried again
            log.warning("Office closures pass failed: %s", type(exc).__name__)


async def closures_loop(since: datetime | None) -> None:
    started = False
    while True:
        try:
            if not started:
                await office_closures.mark_started(utc_naive_now())
                started = True
            await pass_once(since, utc_naive_now())
        except Exception as exc:
            log.warning("Office closures start failed: %s", type(exc).__name__)
        await asyncio.sleep(PASS_S)
