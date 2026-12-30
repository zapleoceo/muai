"""Queue side of media-worker: claim/lease, finalize, retry policy."""
from __future__ import annotations

import json
import logging
import os
import re
from uuid import uuid4

from sqlalchemy import CursorResult, text
from vera_shared.control import is_backfill_paused, reserve_backfill_allowance
from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger("media-worker")

# ПРЕДЕЛ ПАРАЛЛЕЛИЗМА: число полос, каждая берёт по одной строке и не ждёт
# соседнюю (__main__._lane). Столько фото держим в памяти и в полёте у брокера.
# Два, а не три: пик памяти 2×124 МБ укладывается в mem_limit, а всплеск
# запросов к облачным ключам — вдвое, а не втрое (openrouter отбивал 429 даже
# при подаче по одному).
BATCH = int(os.environ.get("MEDIA_BATCH", "2"))
# Бронь короткая: __main__._renewed продлевает её каждые RENEW_S, пока строка в работе, а
# после гибели процесса она кончается сама. Срок покрывает голосовое целиком (скачивание до
# 60 с и ответ до 120 с): его вызов без номера задания, и второй, пока идёт первый, стоил бы
# ещё одной оплаты, если база недоступна для продления.
LEASE_MIN = int(os.environ.get("MEDIA_LEASE_MIN", "5"))
RENEW_S = 60.0
MAX_MEDIA_RETRIES = 3
BACKOFF_MIN = [2, 15]   # bounded retries
_DOWNLOAD_BACKOFF = (2, 4, 8, 15)
_DOWNLOAD_TRANSIENT = re.compile(r"download: HTTP (?:429|500|502|503|504)(?=:|$)", re.IGNORECASE)


#: Подстроки ошибок, после которых повторять бессмысленно. Один список на
#: оба решения — «сдаваться ли сразу» (`_plan_failure`) и «возвращать ли в
#: очередь потом» (`media_permanent` → `media_requeue.top_up`). До 12.09.2026
#: ошибки скачивания намеренно не были permanent («разовая осечка Telethon
#: мыслима»): замер за 4 часа после доливки дал 307 попыток на «Could not
#: find the input entity» и ноль успехов среди них — три круга на каждое
#: такое фото это чистый простой очереди. Пир, которого нет в сессии, не
#: появится в ней через 2 минуты; удалённое сообщение не вернётся.
#: Значение — короткий код для `failure_code`.
_PERMANENT_MARKERS: dict[str, str] = {
    "access denied": "access_denied",
    "permission denied": "access_denied",
    "forbidden": "access_denied",
    "unauthorized": "access_denied",
    "broker_url": "not_configured",                        # брокер не сконфигурирован
    "empty text": "empty_answer",                          # vision safety-block / пустой ответ
    "too large": "too_large",                              # больше лимита — не влезет никогда
    "timed out": "timeout",                                # зависший файл зависнет снова
    "could not find the input entity": "peer_unknown",     # пира нет в сессии Telethon
    "message not found": "message_gone",                   # сообщение удалено
    "no media on this message": "no_media",                # медиа в сообщении уже нет
    "download returned none": "file_gone",                 # ингестор не отдал файл (удалён)
}
_OTHER_CODES = {
    "cut off": "interrupted",
    "still pending": "job_pending",
    "missing chat_id": "no_reference",
    "unsupported media_kind": "unsupported_kind",
}
_STAGES = ("download", "vision", "whisper")

#: Код ответа в тексте ошибки. Форматов у нас минимум три и они разъезжаются:
#: `http 413: audio > 25MB` (recognize.py), `broker 400: {"detail":…}` и
#: `broker poll 502: …` (shared/llm/broker_client.py), `broker whisper HTTP 413:
#: …`. До 17.09.2026 список маркеров держал только литералы вида «http 400»,
#: поэтому `broker 400` мимо него проходил: ошибка считалась временной,
#: `media_permanent` оставался false и `media_requeue.top_up` каждые три часа
#: возвращал событие в очередь. Замер за 48 часов до фикса: 4 события, 115
#: срабатываний `broker 400` и 1 `broker 413`, 39 деградаций — вечный круг.
#: Поэтому сопоставляем по СМЫСЛУ (код), а не по написанию: слово-маркер и
#: трёхзначный код СРАЗУ за ним (между ними только пробел/двоеточие) — так же
#: ловится и четвёртый формат, если появится. Зазор намеренно узкий: широкий
#: («любые не-цифры в пределах 20 символов») цеплял число из ТЕЛА сообщения, и
#: `whisper: file is 413 seconds long` — обычный длинный файл — уезжал в
#: `media_permanent` навсегда. Код ответа стоит вплотную к маркеру во всех
#: четырёх реальных форматах, тело сообщения — никогда.
_STATUS_RE = re.compile(
    r"\b(?:http|https|broker|whisper|vision|poll|status|code)\b[\s:=-]{0,3}(\d{3})\b",
    re.IGNORECASE,
)

#: 4xx = запрос плохой сам по себе, повтор его не исправит. Исключение — 429:
#: это темп, а не запрос. 5xx тоже остаются временными (в частности 503 «no
#: provider»: ключи выходят из кулдауна за минуты).
_TRANSIENT_STATUSES: frozenset[int] = frozenset({429})


def _is_permanent_status(err: str) -> bool:
    match = _STATUS_RE.search(err)
    if match is None:
        return False
    status = int(match.group(1))
    return 400 <= status < 500 and status not in _TRANSIENT_STATUSES


def _is_permanent(err: str) -> bool:
    """Retrying won't help: degrade now and never re-queue."""
    e = err.lower()
    return any(marker in e for marker in _PERMANENT_MARKERS) or _is_permanent_status(e)


def failure_code(err: str) -> str:
    """Короткий код причины из постоянного набора, например `vision_http_503`: текст ошибки сюда не попадает."""
    e = err.lower()
    status = _STATUS_RE.search(e)
    known = (code for marker, code in {**_PERMANENT_MARKERS, **_OTHER_CODES}.items() if marker in e)
    code = f"http_{status.group(1)}" if status else next(known, "error")
    stage = e.partition(":")[0]
    return f"{stage}_{code}" if stage in _STAGES else code


#: Постоянные ошибки, которые на ХОЛОДНОМ кэше Telethon выглядят так же, как
#: на удалённом сообщении. См. `_plan_failure`: одна повторная попытка.
_COLD_CACHE_MARKERS: tuple[str, ...] = ("could not find the input entity",)


def _is_cold_cache(err: str) -> bool:
    e = err.lower()
    return any(marker in e for marker in _COLD_CACHE_MARKERS)


# Kinds recognised via the vision pool (chat_async capability="vision") vs the
# separate whisper pool. When vision is circuit-broken we can still drain voice.
_VOICE_KINDS = ("voice", "audio")


async def _claim_batch(limit: int = BATCH, *, voice_only: bool = False) -> list[dict]:
    """Claim media_pending whose retry window is due.

    media_next_retry_at lives in metadata (jsonb) — NULL means never tried.
    Filtering by it means a failed event with a future retry time is SKIPPED,
    so the queue advances instead of looping on the first N forever.
    `limit` is trimmed by the backfill rate limiter. `voice_only` claims only
    voice/audio (whisper pool) — used while the vision circuit is open so a
    vision budget-cap doesn't also stall speech transcription.
    """
    if limit <= 0:
        return []
    # Атомарный захват: одним UPDATE ставим срок брони и её владельца и возвращаем строки.
    # Владелец (media_lease_id) постоянен, пока срок продлевается, и по нему сверяются все
    # записи. Снимают его _release и итог попытки, поэтому просроченная строка с владельцем
    # (`died`) означает оборванную попытку.
    kind_filter = (
        "AND metadata->>'media_kind' IN ('voice','audio')" if voice_only else ""
    )
    async with get_session() as s:
        rs = (await s.execute(text(f"""
            UPDATE events SET metadata = COALESCE(events.metadata, '{{}}'::jsonb) || jsonb_build_object(
                'media_next_retry_at', (NOW() + make_interval(mins => {LEASE_MIN}))::text,
                'media_lease_id', CAST(:lease AS text))
            FROM (
                SELECT id, metadata ? 'media_lease_id' AS died FROM events
                WHERE source IN ('telegram', 'whatsapp') AND triage_status = 'media_pending'
                  AND (
                    metadata->>'media_next_retry_at' IS NULL
                    OR (metadata->>'media_next_retry_at')::timestamp < NOW()
                  )
                  {kind_filter}
                -- voice/audio вперёд фото: whisper-пул быстрый и дешёвый, а
                -- речь — самый ценный контент; vision медленный (free-tier
                -- ~130/сутки) и не должен морозить транскрипцию голосовых.
                -- Внутри каждого класса — newest-first (живые впереди бэклога),
                -- поэтому массовый requeue старых провалов не тормозит свежие.
                ORDER BY (metadata->>'media_kind' IN ('voice','audio')) DESC, id DESC
                FOR UPDATE SKIP LOCKED
                LIMIT :lim
            ) picked
            WHERE events.id = picked.id
            RETURNING events.id, events.source, events.source_event_id, events.account,
                      events.content_text, events.metadata, picked.died
        """), {"lim": limit, "lease": uuid4().hex})).mappings().all()
    return [dict(r) for r in rs]


def _lease(row: dict) -> str | None:
    return (row.get("metadata") or {}).get("media_lease_id")


async def _renew(row: dict) -> None:
    """Move the end of the own lease. LeaseLost: another worker has the row."""
    async with get_session() as s:
        res = await s.execute(text(f"""
            UPDATE events SET metadata = jsonb_set(metadata, '{{media_next_retry_at}}',
                to_jsonb((NOW() + make_interval(mins => {LEASE_MIN}))::text))
            WHERE id = :id AND source IN ('telegram', 'whatsapp') AND triage_status = 'media_pending'
              AND metadata->>'media_lease_id' = :lease
        """), {"id": row["id"], "lease": _lease(row)})
    _own(res, row["id"])


async def _release(row: dict) -> None:
    """Give back a row whose recognition was interrupted. Only the own lease is dropped, no attempt is spent,
    and the broker job stays noted: the next worker takes its answer."""
    async with get_session() as s:
        await s.execute(text("""
            UPDATE events SET metadata = metadata - 'media_next_retry_at' - 'media_lease_id'
            WHERE id = :id AND source IN ('telegram', 'whatsapp') AND triage_status = 'media_pending'
              AND metadata->>'media_lease_id' = :lease
        """), {"id": row["id"], "lease": _lease(row)})
    log.info("event %s: interrupted by shutdown → back to the queue", row["id"])


class LeaseLost(Exception):
    """Another worker has the row now: neither a submit nor a result may come from this one."""


def _own(res: CursorResult, event_id: int) -> None:
    if res.rowcount != 1:
        raise LeaseLost(f"event {event_id}: the lease has passed to another worker")


async def _note(row: dict, **facts: object) -> None:
    """Write facts about the broker job to the row, while the lease is still ours."""
    async with get_session() as s:
        res = await s.execute(text("""
            UPDATE events SET metadata = metadata || CAST(:facts AS jsonb)
            WHERE id = :id AND source IN ('telegram', 'whatsapp') AND triage_status = 'media_pending'
              AND metadata->>'media_lease_id' = :lease
        """), {"id": row["id"], "facts": json.dumps(facts), "lease": _lease(row)})
    _own(res, row["id"])


async def _submit_key(row: dict) -> str:
    """The key of the submit, written before it. With the same key the broker returns the same job, so a worker
    that does not know whether the submit arrived may repeat it. If the write fails or the lease is lost,
    nothing is submitted. A known key is written again: that checks the lease."""
    key = (row.get("metadata") or {}).get("media_submit_key") or f"media-vision-{row['id']}-{uuid4().hex}"
    await _note(row, media_submit_key=key)
    return key


async def _keep_job(row: dict, job_id: int | str) -> None:
    """The id of an accepted job. A lost note is harmless: the key finds the same job."""
    try:
        await _note(row, media_job_id=job_id)
    except LeaseLost:
        raise
    except Exception as e:
        log.warning("event %s: broker job not saved: %s", row["id"], type(e).__name__)


async def _on_success(event_id: int, meta: dict, append: str, extra_meta: dict | None = None) -> None:
    """Append recognized text + merge extra metadata (how the media was
    recognized: media_recognition=ok_local|ok_broker — voice AND photo).

    The status and the own lease in WHERE: a worker that outlived its lease must
    not add the text for the one that has the row now, or add it a second time."""
    async with get_session() as s:
        res = await s.execute(text("""
            UPDATE events
            SET content_text = content_text || :app,
                triage_status = 'pending',
                triage_error = NULL,
                metadata = (COALESCE(metadata, '{}'::jsonb) || CAST(:extra AS jsonb))
                           - 'media_job_id' - 'media_submit_key' - 'media_lease_id'
                           - 'media_failure_code' - 'media_failed_at'
            WHERE id = :id AND source IN ('telegram', 'whatsapp') AND triage_status = 'media_pending'
              AND metadata->>'media_lease_id' IS NOT DISTINCT FROM CAST(:lease AS text)
        """), {"app": append, "extra": json.dumps(extra_meta or {}),
               "id": event_id, "lease": meta.get("media_lease_id")})
    _own(res, event_id)


def _plan_failure(meta: dict | None, err: str) -> dict:
    """Pure decision: given prior metadata + an error, decide degrade-vs-retry.

    Returns a plan dict (no DB, no clock) so it's unit-testable:
      degrade=True            → hand to normal triage now (placeholder kept)
      degrade=False           → schedule a backoff retry
      retry_count, backoff_min, action(for logs)
    Only a transient download before broker submission is safe to repeat indefinitely."""
    retries = int((meta or {}).get("media_retry_count", 0))
    # Ошибка холодного кэша получает РОВНО одну повторную попытку: воркер
    # греет кэш пиров Telethon на старте (warm_entity_cache), но best-effort —
    # если ингестор ещё грузится, он сдаётся через 5 минут и идёт клеймить.
    # Пометить фото вечно-недостижимым по первой же осечке в этом окне —
    # потеря; вторая осечка через 2 минуты — уже факт.
    permanent = _is_permanent(err)
    if _is_cold_cache(err) and retries == 0:
        permanent = _is_permanent_status(err) or any(
            marker in err.lower() for marker in _PERMANENT_MARKERS if marker not in _COLD_CACHE_MARKERS
        )
    # A lost Vision response can be recovered only with the same idempotency key or job.
    resume = (meta or {}).get("media_job_id") or (meta or {}).get("media_submit_key")
    if err.startswith("whisper:") or (err.startswith("vision:") and not resume):
        permanent = True
    # Even a resumed broker job can submit a replacement. Limit the exemption to fresh reads.
    safe_read = bool(_DOWNLOAD_TRANSIENT.match(err)) and not any(
        (meta or {}).get(key) for key in ("media_job_id", "media_submit_key")
    )
    if permanent or (not safe_read and retries + 1 >= MAX_MEDIA_RETRIES):
        return {
            "degrade": True,
            "permanent": permanent,
            "action": "degraded(permanent)" if permanent else "degraded",
            "retry_count": retries,
            "backoff_min": 0,
        }
    steps = _DOWNLOAD_BACKOFF if safe_read else BACKOFF_MIN
    backoff = steps[min(retries, len(steps) - 1)]
    return {
        "degrade": False,
        "action": f"retry#{retries + 1} in {backoff}m",
        "retry_count": retries + 1,
        "backoff_min": backoff,
    }


async def _on_failure(event_id: int, meta: dict, err: str,
                      carry_meta: dict | None = None, *, keep_job: bool = False) -> str:
    """Apply the failure plan. Degraded events keep their placeholder
    ([photo]/[voice: Ns]) and go to 'pending' so they still enter the brain —
    recognition is best-effort. Returns the action taken for logging.
    `carry_meta` — что попытка хочет передать следующей (media_job_id
    недосчитанной брокером джобы, media_submit_key неясной отправки); пишется только на ветке ретрая.
    `keep_job` — попытка оборвалась, её задание могло дать ответ: при сдаче заметки тоже
    остаются, и доливка заберёт его, а не оплатит новое."""
    # Only the current attempt can confirm a job still exists. An ended job drops its id.
    decision_meta = {**meta, **(carry_meta or {})}
    if err.startswith("vision:"):
        for field in ("media_job_id", "media_submit_key"):
            if not (carry_meta or {}).get(field):
                decision_meta.pop(field, None)
    plan = _plan_failure(decision_meta, err)
    # Разбор стирает triage_error, а метаданные не трогает: причина остаётся здесь.
    failure = {"media_failure_code": failure_code(err), "media_failed_at": utc_naive_now().isoformat()}

    if plan["degrade"]:
        # media_permanent пишем В МЕТАДАННЫЕ, а не полагаемся на triage_error:
        # после деградации событие уходит в обычный триаж, и тот на успехе
        # ставит triage_error = NULL. Доливка очереди (scripts/media_requeue.py)
        # отсеивала недостижимое медиа именно по triage_error — и метки к тому
        # моменту уже не было. Итог: 468 событий, файлов которых физически нет
        # (сообщение удалено, пир не резолвится), крутились по три попытки
        # каждые три часа бесконечно, съедая четверть пропускной способности.
        # Метаданные триаж не трогает.
        async with get_session() as s:
            res = await s.execute(text("""
                UPDATE events
                SET triage_status = 'pending',
                    triage_error = :err,
                    metadata = jsonb_set(
                      jsonb_set(
                        (COALESCE(metadata, '{}'::jsonb) - 'media_lease_id'
                         - 'media_job_id' - 'media_submit_key') || CAST(:kept AS jsonb)
                         || CAST(:failure AS jsonb),
                        '{media_recognition}', '"failed"'
                      ),
                      '{media_permanent}', CAST(:perm AS jsonb)
                    )
                WHERE id = :id AND source IN ('telegram', 'whatsapp') AND triage_status = 'media_pending'
                  AND metadata->>'media_lease_id' IS NOT DISTINCT FROM CAST(:lease AS text)
            """), {"err": err[:300], "id": event_id, "lease": meta.get("media_lease_id"),
                   "failure": json.dumps(failure), "kept": json.dumps(carry_meta if keep_job and carry_meta else {}),
                   "perm": "true" if plan["permanent"] else "false"})
        _own(res, event_id)
        return plan["action"]

    # Backoff retry. retry_count bound as text → cast to int inside to_jsonb
    # via CAST() (NOT '::int' — SQLAlchemy text() mangles '::' next to a bind).
    # next_retry_at computed server-side with make_interval(mins => …).
    async with get_session() as s:
        res = await s.execute(text("""
            UPDATE events
            SET triage_error = :err,
                metadata = jsonb_set(
                  jsonb_set(
                    -- media_job_id живёт, пока жива джоба брокера: carry
                    -- приносит его заново для «still pending», а ключ — когда
                    -- судьба отправки неизвестна; другой провал стирает оба.
                    (COALESCE(metadata, '{}'::jsonb) - 'media_lease_id'
                     - 'media_job_id' - 'media_submit_key') || CAST(:carry AS jsonb)
                     || CAST(:failure AS jsonb),
                    '{media_retry_count}', to_jsonb(CAST(:cnt AS integer))
                  ),
                  '{media_next_retry_at}',
                  to_jsonb(
                    (NOW() + make_interval(mins => CAST(:backoff AS integer)))::text
                  )
                )
            WHERE id = :id AND source IN ('telegram', 'whatsapp') AND triage_status = 'media_pending'
              AND metadata->>'media_lease_id' IS NOT DISTINCT FROM CAST(:lease AS text)
        """), {"err": err[:300], "cnt": plan["retry_count"],
               "backoff": plan["backoff_min"], "id": event_id,
               "lease": meta.get("media_lease_id"),
               "failure": json.dumps(failure), "carry": json.dumps(carry_meta or {})})
    _own(res, event_id)
    return plan["action"]


async def _claim_limit(want: int = BATCH) -> int:
    """How many media events this cycle may claim. 0 = skip (paused or rate
    budget spent); else `want` capped by the even-tempo allowance."""
    if await is_backfill_paused():
        return 0
    granted = await reserve_backfill_allowance(want)
    if granted is None:
        return want
    return granted
