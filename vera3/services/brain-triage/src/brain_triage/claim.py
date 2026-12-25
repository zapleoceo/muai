"""Claim-batch DB query + group-chat classification/chunking for batching."""
from __future__ import annotations

from datetime import timedelta
from itertools import groupby

from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

from brain_triage.config import (
    BATCH_SIZE,
    BULK_BATCH_CHARS,
    BULK_EVENT_OVERHEAD_CHARS,
    LIVE_WINDOW_S,
    TRIAGE_GROUP_BATCH_MAX_CHARS,
    TRIAGE_GROUP_BATCH_SIZE,
)

# Только порядок: первый проход берёт живые сообщения, второй добирает пачку остальными.
# Два простых запроса, а не сортировка по признаку: каждый идёт по ix_events_pending_claim,
# иначе при большом архиве в очереди каждый claim сортировал бы её целиком.
_LIVE_SQL = "AND occurred_at > :live_since AND NOT COALESCE(metadata ? 'bulk', FALSE)"

# Ошибка BrokerJobPending: Брокер ещё считает задание, его номер стоит в тексте. Прежнее задание
# находится только по тому же составу пачки, поэтому такие события забираются все вместе.
_WAITING_MARK = "still pending after"
_CLAIM_LOCK_KEY = 716522401126


def is_bulk(row: EventRow) -> bool:
    """Письмо рассылки: признак ставит ingestor_gmail.message_parse.bulk_markers."""
    return "bulk" in (row.metadata_ or {})


def is_live(row: EventRow) -> bool:
    """Свежее и не рассылка. То же условие, что _LIVE_SQL."""
    return (row.occurred_at is not None and not is_bulk(row)
            and row.occurred_at > utc_naive_now() - timedelta(seconds=LIVE_WINDOW_S))


def _claim_sql(only: str = "") -> str:
    return f"""
            UPDATE events
            SET triage_status = 'processing',
                triage_started_at = NOW(),
                triage_next_retry_at = NULL
            WHERE id IN (
              SELECT id FROM events
              WHERE triage_status = 'pending' AND content_text != '' {only}
              ORDER BY occurred_at DESC
              LIMIT :batch
              FOR UPDATE SKIP LOCKED
            )
            RETURNING id, source, source_event_id, account, category,
                      content_text, occurred_at, importance, metadata,
                      triage_started_at, triage_error, triage_retry_count, received_at
            """


async def _claim_waiting(s: AsyncSession, taken: list[RowMapping]) -> tuple[list[RowMapping], list[str]]:
    """Добрать ждущие пачки, начатые в `taken`. Чужая транзакция держит строку пачки: ждать её нельзя
    (взаимная блокировка, и стоят все реплики), поэтому пачка возвращается целиком до следующего захвата."""
    waiting = sorted({m["triage_error"] for m in taken if _WAITING_MARK in (m["triage_error"] or "")})
    if not waiting:
        return taken, []
    rs = await s.execute(text(_claim_sql("AND triage_error = ANY(:waiting)")), {"waiting": waiting, "batch": None})
    taken = [*taken, *rs.mappings().all()]
    busy = list(await s.scalars(text(
        "SELECT DISTINCT triage_error FROM events WHERE triage_status = 'pending' AND content_text != '' "
        "AND triage_error = ANY(:waiting)"), {"waiting": waiting}))
    if busy:
        await s.execute(text("UPDATE events SET triage_status = 'pending', triage_started_at = NULL "
                             "WHERE id = ANY(:ids)"),
                        {"ids": [m["id"] for m in taken if m["triage_error"] in busy]})
    return [m for m in taken if m["triage_error"] not in busy], busy


async def _claim_batch(limit: int = BATCH_SIZE) -> list[EventRow]:
    """Захватить batch событий через UPDATE ... RETURNING *: живые сообщения, затем остальные.

    Старый код делал UPDATE + второй SELECT — между ними окно для гонки/потери
    видимости. Теперь всё в одной сессии, и `triage_started_at = NOW()` ставится
    атомарно вместе с claim'ом. `limit` урезается rate-лимитером бэкфилла.

    События одного ждущего задания Брокера забираются целиком, даже сверх `limit`: это один вызов,
    а часть пачки создала бы второе задание. Блокировка на время захвата не даёт двум репликам
    поделить такую пачку между собой.
    """
    if limit <= 0:
        return []
    async with get_session() as s:
        await s.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _CLAIM_LOCK_KEY})
        since = utc_naive_now() - timedelta(seconds=LIVE_WINDOW_S)
        mappings: list[RowMapping] = []
        skipped: list[str] = []     # занятые пачки: их место в этом захвате достаётся другим событиям
        while (room := limit - len(mappings)) > 0:
            # Ждущую пачку добирает _claim_waiting, там пауза отдельного события не важна.
            free = ("AND COALESCE(triage_error, '') != ALL(CAST(:skipped AS text[])) "
                    "AND (triage_next_retry_at IS NULL OR triage_next_retry_at <= NOW())")
            rs = await s.execute(text(_claim_sql(f"{_LIVE_SQL} {free}")),
                                 {"batch": room, "live_since": since, "skipped": skipped})
            taken = list(rs.mappings().all())
            if len(taken) < room:
                rs = await s.execute(text(_claim_sql(free)), {"batch": room - len(taken), "skipped": skipped})
                taken += rs.mappings().all()
            taken, busy = await _claim_waiting(s, taken)
            mappings += taken
            if not busy:
                break
            skipped += busy

    if not mappings:
        return []

    # Лёгкие detached объекты — не нужно второй SELECT, ORM не требуется
    out: list[EventRow] = []
    for m in mappings:
        ev = EventRow(
            id=m["id"], source=m["source"], source_event_id=m["source_event_id"],
            account=m["account"], category=m["category"],
            content_text=m["content_text"], occurred_at=m["occurred_at"],
            importance=m["importance"], metadata_=m["metadata"],
            # для fence финальных UPDATE'ов и исключения batch-miss из групп
            triage_started_at=m["triage_started_at"],
            triage_error=m["triage_error"],
            triage_retry_count=m["triage_retry_count"], received_at=m["received_at"],
        )
        out.append(ev)
    return out


def chat_kind(row: EventRow) -> str:
    """private | group | channel | other — из metadata события.

    Новые события (после фикса is_channel/is_group) несут явное
    metadata.chat_kind. Для существующего backlog (записан до фикса)
    считаем то же самое из старых chat_type/is_supergroup — ничего не
    теряем, весь текущий backlog классифицируем на лету, без миграции.
    """
    meta = row.metadata_ or {}
    if "chat_kind" in meta:
        return meta["chat_kind"] or "other"
    chat_type = meta.get("chat_type")
    if chat_type == "user":
        return "private"
    if chat_type in {"chat", "chatfull"}:
        return "group"
    if chat_type == "channel":
        return "group" if meta.get("is_supergroup") else "channel"
    return "other"


def _chunk_group_rows(
    rows: list[EventRow],
    max_batch: int = TRIAGE_GROUP_BATCH_SIZE,
    max_chars: int = TRIAGE_GROUP_BATCH_MAX_CHARS,
    overhead: int = 0,
) -> list[list[EventRow]]:
    """Пачки для группового батчинга: до max_batch событий, но не больше
    max_chars суммарного текста — один аномально длинный текст не должен
    раздувать один LLM-вызов."""
    chunks: list[list[EventRow]] = []
    current: list[EventRow] = []
    current_chars = 0
    for row in rows:
        length = len(row.content_text or "") + overhead
        if current and (len(current) >= max_batch or current_chars + length > max_chars):
            chunks.append(current)
            current, current_chars = [], 0
        current.append(row)
        current_chars += length
    if current:
        chunks.append(current)
    return chunks


def chunk_by_job(rows: list[EventRow], **caps: int) -> list[list[EventRow]]:
    """Пачки, живые события первыми. События с одной прошлой ошибкой идут вместе и по порядку id:
    в ошибке стоит номер ждущей джобы, и тот же состав вернёт её ответ вместо нового вызова."""
    ordered = sorted(rows, key=lambda r: (r.triage_error or "", not is_live(r), r.id))
    return [sorted(chunk, key=lambda r: r.id)
            for _, same in groupby(ordered, key=lambda r: r.triage_error or "")
            for chunk in _chunk_group_rows(list(same), **caps)]


def chunk_bulk_rows(rows: list[EventRow]) -> list[list[EventRow]]:
    """Пачки писем рассылки. Что не вошло в размер (BULK_BATCH_CHARS), идёт следующей пачкой."""
    return chunk_by_job(rows, max_chars=BULK_BATCH_CHARS, overhead=BULK_EVENT_OVERHEAD_CHARS)
