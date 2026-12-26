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
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta

from sqlalchemy import bindparam, select, text

from vera_shared import media_backlog, media_whatsapp
from vera_shared.chat_activity import min_own_messages, own_message_count
from vera_shared.control import get_control, set_control
from vera_shared.db.advisory import try_advisory_lock
from vera_shared.db.engine import allow_longer, get_session
from vera_shared.db.models import EventRow
from vera_shared.media_policy import (
    RECOGNIZED_MEDIA_KINDS,
    SKIP_NO_PARTICIPATION,
    media_skip_reason,
)
from vera_shared.telegram_peer import peer_sql
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger("media-requeue")

TARGET = int(os.environ.get("VERA_MEDIA_QUEUE_TARGET", "800"))

#: Провал, после которого повторять бессмысленно: сообщение или файл больше не
#: достать. Остальные провалы — транспортные, их и доливаем.
#:
#: Решение принимает media-worker и пишет его в `metadata.media_permanent`.
#: Раньше здесь стоял список LIKE-шаблонов по `triage_error` — и он не работал
#: ни дня: деградированное событие уходит в обычный триаж, а тот на успехе
#: ставит `triage_error = NULL`. К моменту доливки метки уже не было, фильтр
#: видел пустую строку и пропускал всё. 468 событий, файлов которых физически
#: нет, крутились по три попытки каждые три часа бесконечно.
#:
#: У событий, деградировавших ДО этой правки, поля нет — они получат ещё один
#: проход и будут помечены на нём. Отсюда COALESCE, а не сравнение с false.
#: Сравнение строкой, а не `::boolean`: очередь и её уборка обязаны
#: проверяться тестами на SQLite, где такого каста нет.


#: Проход по тексту всех событий, дольше общего срока запроса.
SCAN_S = 300


async def _rows(sql: str, _expanding: tuple[str, ...] = (), **params) -> list[dict]:
    stmt = text(sql)
    if _expanding:
        stmt = stmt.bindparams(*(bindparam(n, expanding=True) for n in _expanding))
    async with get_session() as s:
        await allow_longer(s, statement_s=SCAN_S)
        return [dict(r) for r in (await s.execute(stmt, params)).mappings().all()]


async def _retag(ids: list[int], *, status: str, drop_keys: tuple[str, ...] = (),
                 set_meta: dict | None = None) -> int:
    """Сменить статус и метаданные пачке событий.

    Через ORM, а не UPDATE с `jsonb_build_object` и `id = ANY(...)`: те есть
    только в Postgres, а очередь и её уборка обязаны проверяться тестами на
    SQLite. Объёмы маленькие (очередь ≤ 800), так что цена нулевая.
    """
    if not ids:
        return 0
    async with get_session() as s:
        rows = (await s.execute(
            select(EventRow).where(
                EventRow.id.in_(ids),
                EventRow.source.in_(("telegram", "whatsapp")),
                EventRow.triage_status == ("done" if status == "media_pending" else "media_pending"),
            ).with_for_update(skip_locked=True))).scalars().all()
        for row in rows:
            meta = dict(row.metadata_ or {})
            for key in (*drop_keys, "media_lease_id"):   # бронь прежнего исполнителя кончилась
                meta.pop(key, None)
            meta.update(set_meta or {})
            row.metadata_ = meta          # присваиваем новый dict: мутацию ORM не видит
            row.triage_status = status
            row.triage_error = None
        return len(rows)


async def _verdicts(rows: list[dict], min_own: int) -> dict[int, str | None]:
    """id события → причина пропуска (None = распознаём). Кэш на чат внутри."""
    out: dict[int, str | None] = {}
    for row in rows:
        own = await own_message_count(row["chat_id"])
        out[row["id"]] = media_skip_reason(
            row["media_kind"], row["chat_kind"],
            own_messages=own, min_own_messages=min_own)
    return out


async def sweep(min_own: int, dry_run: bool) -> dict[str, int]:
    """Шаг 1: выкинуть из очереди то, что политика не пропускает."""
    rows = await _rows(f"""
        SELECT id,
               {peer_sql()} AS chat_id,
               metadata->>'chat_kind'  AS chat_kind,
               metadata->>'media_kind' AS media_kind
        FROM events WHERE source = 'telegram' AND triage_status = 'media_pending'
    """)
    verdicts = await _verdicts(rows, min_own)
    drop = {eid: reason for eid, reason in verdicts.items() if reason is not None}
    counts: dict[str, int] = {}
    for reason in drop.values():
        counts[reason] = counts.get(reason, 0) + 1
    if drop and not dry_run:
        for reason in counts:
            counts[reason] = await _retag([eid for eid, r in drop.items() if r == reason],
                         status="pending",
                         set_meta={"media_skip_reason": reason,
                                   "needs_recognition": False})
    return counts


async def revisit(min_own: int, dry_run: bool) -> int:
    """Шаг 2: вернуть пропущенное по «нет участия», если участие появилось."""
    rows = await _rows(f"""
        SELECT id,
               {peer_sql()} AS chat_id,
               metadata->>'chat_kind'  AS chat_kind,
               metadata->>'media_kind' AS media_kind
        FROM events
        WHERE source = 'telegram' AND triage_status = 'done'
          AND metadata->>'media_skip_reason' = :reason
    """, reason=SKIP_NO_PARTICIPATION)
    verdicts = await _verdicts(rows, min_own)
    back = [eid for eid, reason in verdicts.items() if reason is None]
    if back and not dry_run:
        return await _retag(back, status="media_pending",
                     drop_keys=("media_skip_reason",),
                     set_meta={"needs_recognition": True})
    return len(back)


async def top_up(min_own: int, dry_run: bool) -> tuple[int, int, int]:
    """Шаг 3: долить очередь из восстановимых провалов. (было, добавлено, остаток)."""
    pending = (await _rows(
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
    # Без времени включения не берём ничего, старые — в пределах бюджета.
    since = await media_whatsapp.since()
    whatsapp = "" if since is None else (
        "OR (e.source = 'whatsapp' AND e.metadata->>'media_kind' = 'image' AND e.metadata->>'media_text' IS NULL)")
    old = "false" if since is None else "e.source = 'whatsapp' AND e.occurred_at < :since"
    candidates = await _rows(f"""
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
               e.metadata->>'media_kind' AS media_kind,
               {old} AS old_whatsapp
        FROM events e
        LEFT JOIN own ON own.chat_id = {peer_sql(aliased=True)}
        WHERE (e.source = 'telegram' {whatsapp})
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
        _expanding=("kinds",), **({} if since is None else {"since": since}))
    verdicts = await _verdicts(candidates, min_own)
    # Порядок из SQL сохраняем: голосовые вперёд, дальше свежие.
    allowed = [row for row in candidates if verdicts[row["id"]] is None]
    old_ids = [row["id"] for row in allowed if row["old_whatsapp"]]
    over = set(old_ids[await media_whatsapp.old_allowance(since):]) if since and old_ids else set()
    take = [row["id"] for row in allowed if row["id"] not in over][:need]
    added = len(take)
    if take and not dry_run:
        added = await _retag(take, status="media_pending",
                     drop_keys=("media_recognition", "media_retry_count",
                                "media_next_retry_at", "media_skip_reason"),
                     set_meta={"needs_recognition": True})
    rejected = len(candidates) - len([1 for v in verdicts.values() if v is None])
    return pending, added, rejected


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
    rows = await _rows(f"""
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

    dropped = await sweep(min_own, dry_run)
    returned = await revisit(min_own, dry_run)
    was, added, rejected = await top_up(min_own, dry_run)

    prefix = "[dry-run] " if dry_run else ""
    log.info("%sочередь была %d, порог участия %d", prefix, was, min_own)
    if dropped:
        log.info("%sвыкинуто как непроходящее политику: %s", prefix,
                 ", ".join(f"{r}={n}" for r, n in sorted(dropped.items())))
    if returned:
        log.info("%sвозвращено (участие появилось): %d", prefix, returned)
    log.info("%sдолито %d, из кандидатов отсеяно политикой %d", prefix, added, rejected)
    total, left = await measure(min_own, dry_run)
    log.info("%sполитика пропускает %d медиа, не распознано %d", prefix, total, left)
