"""Шаг 3 прохода по очереди медиа: доливка до `VERA_MEDIA_QUEUE_TARGET` из восстановимых провалов."""
from __future__ import annotations

import os

from vera_shared import media_requeue_review, media_requeue_rows
from vera_shared.media_policy import RECOGNIZED_MEDIA_KINDS
from vera_shared.telegram_peer import peer_sql

TARGET = int(os.environ.get("VERA_MEDIA_QUEUE_TARGET", "800"))

# Провал, после которого повторять бессмысленно: сообщение или файл больше не
# достать. Остальные провалы — транспортные, их и доливаем.
#
# Решение принимает media-worker и пишет его в `metadata.media_permanent`.
# Раньше здесь стоял список LIKE-шаблонов по `triage_error` — и он не работал
# ни дня: деградированное событие уходит в обычный триаж, а тот на успехе
# ставит `triage_error = NULL`. К моменту доливки метки уже не было, фильтр
# видел пустую строку и пропускал всё. 468 событий, файлов которых физически
# нет, крутились по три попытки каждые три часа бесконечно.
#
# У событий, деградировавших ДО этой правки, поля нет — они получат ещё один
# проход и будут помечены на нём. Отсюда COALESCE, а не сравнение с false.
# Сравнение строкой, а не `::boolean`: очередь и её уборка обязаны
# проверяться тестами на SQLite, где такого каста нет.


async def top_up(min_own: int, dry_run: bool) -> tuple[int, int, int]:
    """Шаг 3: долить очередь из восстановимых провалов. (было, добавлено, остаток)."""
    pending = (await media_requeue_rows._rows(
        "SELECT COUNT(*) AS n FROM events WHERE source IN ('telegram', 'whatsapp') AND triage_status='media_pending'"
    ))[0]["n"]
    need = TARGET - pending
    if need <= 0:
        return pending, 0, 0

    # Политика — уже В ЗАПРОСЕ, а не только после него. Раньше окно LIMIT
    # брало самые свежие провалы, а свежие — почти сплошь из чатов, где
    # владелец не пишет: 12.09.2026 из 2 184 кандидатов политика отсеивала
    # 2 149, доливка добирала 11–35 из нужных 546, очередь стояла на ~250
    # вместо 800, и воркер простаивал, хотя подходящих провалов было 8 457 —
    # просто глубже окна. `_verdicts` остаётся окончательным судьёй (там
    # живёт настоящая политика и кэш участия); SQL лишь не тратит окно на
    # заведомый брак. Предикат участия — тот же, что в
    # chat_activity.own_message_count, включая CAST для SQLite.
    #
    # Берём не только провалы, но и то, что распознавать НЕ ПЫТАЛИСЬ вовсе
    # (`media_recognition` отсутствует). 23.09.2026: очередь стояла на нуле,
    # доливка добирала 0, а 1 665 подходящих медиа без единой попытки лежали
    # месяцами — запрос начинался с `= 'failed'` и их не видел в принципе.
    # У «непробованных» требуем пустой `media_skip_reason`: уборка (шаг 1)
    # помечает выкинутое именно им, а не `media_recognition`, и без этого
    # условия доливка тут же тянула бы выкинутое обратно. Вид медиа — из
    # политики: иначе стикеры и документы без метки забили бы окно LIMIT.
    #
    # Из WhatsApp берём картинки личных чатов: участие в группах считается только по
    # Telegram. Аудио WhatsApp сюда не входит. `media_text` ставит разовый прогон.
    candidates = await media_requeue_rows._rows(f"""
        WITH own AS (
            SELECT {peer_sql()} AS chat_id, COUNT(*) AS n
            FROM events
            WHERE source = 'telegram'
              AND CAST(metadata->>'direction' AS TEXT) = 'sent'
            GROUP BY 1
        )
        SELECT e.id,
               {peer_sql(aliased=True)} AS chat_id,
               e.metadata->>'chat_kind'  AS chat_kind,
               e.metadata->>'media_kind' AS media_kind
        FROM events e
        LEFT JOIN own ON own.chat_id = {peer_sql(aliased=True)}
        WHERE (e.source = 'telegram'
               OR (e.source = 'whatsapp' AND e.metadata->>'media_kind' = 'image'
                   AND e.metadata->>'media_text' IS NULL))
          AND (
                e.metadata->>'media_recognition' = 'failed'
             OR (e.metadata->>'media_recognition' IS NULL
                 AND e.metadata->>'media_skip_reason' IS NULL)
          )
          AND e.metadata->>'media_kind' IN :kinds
          AND e.triage_status = 'done'
          AND COALESCE(e.metadata->>'media_permanent', 'false') <> 'true'
          AND COALESCE(e.metadata->>'chat_kind', '') <> 'channel'
          AND (
                e.metadata->>'media_kind' IN ('voice', 'audio')
             OR e.metadata->>'chat_kind' = 'private'
             OR COALESCE(own.n, 0) >= :min_own
          )
        ORDER BY (e.metadata->>'media_kind' IN ('voice','audio')) DESC,
                 e.occurred_at DESC
        LIMIT :lim
    """, lim=need * 2, min_own=min_own, kinds=sorted(RECOGNIZED_MEDIA_KINDS),
        _expanding=("kinds",))
    verdicts = await media_requeue_review._verdicts(candidates, min_own)
    # Порядок из SQL сохраняем: голосовые вперёд, дальше свежие.
    take = [row["id"] for row in candidates if verdicts[row["id"]] is None][:need]
    added = len(take)
    if take and not dry_run:
        added = await media_requeue_rows._retag(take, status="media_pending",
                     drop_keys=("media_recognition", "media_retry_count",
                                "media_next_retry_at", "media_skip_reason"),
                     set_meta={"needs_recognition": True})
    rejected = len(candidates) - len([1 for v in verdicts.values() if v is None])
    return pending, added, rejected
