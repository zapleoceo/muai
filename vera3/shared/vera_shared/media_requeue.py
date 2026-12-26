"""Держит очередь распознавания медиа заполненной — по той же политике, что загрузка.

Заменил `vera-media-requeue.sh`, где условия отбора были копией денилиста
названий чатов прямо в SQL. Одна политика (`vera_shared.media_policy`) на
загрузку, доливку и уборку — расходиться нечему.

Четыре шага за проход (`run`):

1. **Уборка.** Из `media_pending` уходит всё, что сегодняшняя политика не
   пропускает: фото вещательных каналов, стикеры, группы без участия
   владельца. Событие остаётся в мозге с заглушкой `[photo]`, только перестаёт
   занимать место в дефицитной очереди. Причина пишется в `media_skip_reason`.
2. **Пересмотр.** Пропущенное раньше по «нет участия» возвращается, если
   владелец в этом чате уже пишет: решение принимается по данным, а данные
   меняются.
3. **Доливка** до `VERA_MEDIA_QUEUE_TARGET` из восстановимых провалов —
   голосовые вперёд, дальше свежие фото, и только то, что политика пропускает.
4. **Замер.** Сколько медиа политика вообще пропускает и сколько из них ещё не
   распознано — в `app_control`, чтобы дашборд показывал настоящий остаток, а
   не размер рабочего окна. Считается тут, а не в дашборде: политика живёт
   здесь, а на дашборде это был бы второй скан events каждую минуту.

Проход делает media-worker раз в `EVERY` и `scripts/media_requeue.py` вручную. Замок не даёт
двум проходам идти сразу, а время последнего прохода общее: после ручного служба ждёт полный срок.

Здесь — только запуск по сроку. Шаги живут рядом: уборка и пересмотр в `media_requeue_review`,
доливка в `media_requeue_top_up`, замер в `media_requeue_measure`, чтение и смена пометок в
`media_requeue_rows`.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from vera_shared import media_requeue_measure, media_requeue_review, media_requeue_top_up
from vera_shared.chat_activity import min_own_messages
from vera_shared.control import get_control, set_control
from vera_shared.db.advisory import try_advisory_lock
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger("media-requeue")

REQUEUE_LOCK_KEY = 7_340_043
LAST_RUN_KEY = "media_requeue_at"
EVERY = timedelta(hours=3)


async def _due() -> bool:
    last = await get_control(LAST_RUN_KEY)
    return not last or utc_naive_now() - datetime.fromisoformat(last) >= EVERY


async def run(*, dry_run: bool = False, only_if_due: bool = False) -> bool:
    """Один проход. False — его ведёт другой процесс или срок ещё не настал."""
    async with try_advisory_lock(REQUEUE_LOCK_KEY) as got:
        if not got:
            log.info("уход за очередью уже идёт в другом процессе")
            return False
        if only_if_due and not await _due():
            return False
        await _steps(dry_run)
        if not dry_run:
            await set_control(LAST_RUN_KEY, utc_naive_now().isoformat())
    return True


async def _steps(dry_run: bool) -> None:
    min_own = await min_own_messages()

    dropped = await media_requeue_review.sweep(min_own, dry_run)
    returned = await media_requeue_review.revisit(min_own, dry_run)
    was, added, rejected = await media_requeue_top_up.top_up(min_own, dry_run)

    prefix = "[dry-run] " if dry_run else ""
    log.info("%sочередь была %d, порог участия %d", prefix, was, min_own)
    if dropped:
        log.info("%sвыкинуто как непроходящее политику: %s", prefix,
                 ", ".join(f"{r}={n}" for r, n in sorted(dropped.items())))
    if returned:
        log.info("%sвозвращено (участие появилось): %d", prefix, returned)
    log.info("%sдолито %d, из кандидатов отсеяно политикой %d", prefix, added, rejected)
    total, left = await media_requeue_measure.measure(min_own, dry_run)
    log.info("%sполитика пропускает %d медиа, не распознано %d", prefix, total, left)
