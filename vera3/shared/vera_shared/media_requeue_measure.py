"""Шаг 4 прохода по очереди медиа: замер, сколько медиа политика пропускает и сколько не сделано."""
from __future__ import annotations

from vera_shared import media_backlog, media_requeue_rows
from vera_shared.chat_activity import own_message_count
from vera_shared.control import set_control
from vera_shared.media_policy import media_skip_reason
from vera_shared.telegram_peer import peer_sql

#: Ключи замера. Дашборд читает их и только их — считать политику второй раз
#: он не должен.
BACKLOG_TOTAL_KEY = "media_backlog_total"
BACKLOG_LEFT_KEY = "media_backlog_left"


async def measure(min_own: int, dry_run: bool) -> tuple[int, int]:
    """Шаг 4: сколько медиа политика пропускает всего и сколько ещё не сделано.

    Остаток НЕ включает то, чего больше нет в Telegram (`media_permanent`).
    До 23.09.2026 включал: дашборд показывал 6 511, из них 6 012 распознать
    нельзя никогда, и цифра не могла опуститься ниже ~6 000 — выглядело как
    вечный затык при пустой очереди.

    Агрегируем по ЧАТУ, а не по событию: политика решает по чату (тип + участие
    владельца), поэтому сотня строк вместо десятков тысяч, и `own_message_count`
    спрашивается по разу на чат.
    """
    rows = await media_requeue_rows._rows(f"""
        SELECT {peer_sql()} AS chat_id,
               metadata->>'chat_kind'  AS chat_kind,
               metadata->>'media_kind' AS media_kind,
               COUNT(*) AS n
        FROM events
        WHERE source = 'telegram' AND metadata->>'media_kind' IS NOT NULL
        GROUP BY 1, 2, 3
    """)
    total = 0
    for row in rows:
        own = await own_message_count(row["chat_id"])
        if media_skip_reason(row["media_kind"], row["chat_kind"],
                             own_messages=own, min_own_messages=min_own):
            continue
        total += row["n"]
    # Остаток — тем же счётчиком, что показывает дашборд: две реализации одной
    # политики уже расходились, и разошлись бы снова.
    media_backlog.forget()
    left = await media_backlog.unrecognized_left(min_own)
    if not dry_run:
        await set_control(BACKLOG_TOTAL_KEY, str(total))
        await set_control(BACKLOG_LEFT_KEY, str(left))
    return total, left
