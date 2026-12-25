"""Worker loop: SELECT pending events → triage + embed → UPDATE.

Concurrency model:
- N реплик через docker compose `--scale brain-triage=N`
- Каждая реплика берёт batch через `UPDATE ... WHERE id IN (SELECT FOR UPDATE
  SKIP LOCKED) RETURNING *` — реплики не дерутся за одни и те же события
- triage_started_at используется watchdog'ом чтобы вернуть зависшие
  (а НЕ received_at — иначе старые pending мгновенно реверится при подборе)

Responsibilities live in sibling modules (see docs/architecture.md):
prompts.py (templates), schemas.py (json_schema defs), postprocess.py
(nature/project validation), claim.py (claim-batch query + group
classification/chunking), triage_calls.py (LLM calls), concurrency.py
(semaphore wrappers), project_override.py (deterministic project fixup),
background_loops.py (watchdog + retry). This file only owns
process_pending()'s orchestration — claim → embed → dispatch → write —
and main_loop(); its transaction boundaries (triage-status write /
embedding upsert / project override each in their OWN session) are
deliberate, see comments below.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from typing import Any

from sqlalchemy import update
from vera_shared.control import is_backfill_paused, reserve_backfill_allowance
from vera_shared.db.engine import get_session, init_engine
from vera_shared.db.models import EventRow
from vera_shared.graph.rel_policy import rel_extract_skip_reason
from vera_shared.inbox.wake import TRIAGE, try_wake
from vera_shared.redact_cut import mask_then_cut
from vera_shared.text_chunks import llm_excerpt
from vera_shared.text_quality import is_contentless
from vera_shared.timeutil import utc_naive_now

from brain_triage.background_loops import (
    _safe_rel_extract,
    start_background_loops,
    track,
)
from brain_triage.chunks import embed_event_chunks
from brain_triage.claim import (
    _claim_batch,
    chat_kind,
    chunk_bulk_rows,
    chunk_by_job,
    is_bulk,
    is_live,
)
from brain_triage.concurrency import (
    BATCH_MISS_ERROR,
    JOB_RUNNING,
    NO_CAPACITY,
    _process_group_chunk_with_sem,
    _process_one_with_sem,
)
from brain_triage.config import (
    BATCH_EVENT_CHARS,
    BATCH_SIZE,
    CONCURRENCY,
    PACE_BETWEEN_S,
    POLL_INTERVAL_S,
    REL_EXTRACT_MIN_IMPORTANCE,
    WORKER_ID,
)
from brain_triage.embeddings import write_embeddings
from brain_triage.heartbeat import beat
from brain_triage.postprocess import NATURE_BY_SOURCE, SKIP_EMBED_SOURCES
from brain_triage.project_override import apply_project_override
from brain_triage.retry_policy import after_failure, after_outage
from brain_triage.server_fault import settle
from brain_triage.triage_calls import _embed_batch

log = logging.getLogger(__name__)
RETURNED = ("pending", NO_CAPACITY, JOB_RUNNING)


def _returned_values(row: EventRow, status: str, error: str | None) -> dict[str, Any]:
    """Статус, счётчик и пауза события, на которое нет ответа."""
    now = utc_naive_now()
    if status != "pending":
        return after_outage(row.received_at, now, job_running=status == JOB_RUNNING)
    failures = row.triage_retry_count or 0
    if error == BATCH_MISS_ERROR and row.triage_error != BATCH_MISS_ERROR and not failures:
        # Самый первый промах пачки: сразу повтор поодиночке. После другого сбоя промах уже попытка,
        # иначе чередование сбоев удваивало бы число вызовов.
        return {"triage_status": "pending"}
    return after_failure(failures, now)


async def process_pending() -> int:
    """Захватить batch, эмбедить parallel, триаж concurrent, UPDATE."""
    if await is_backfill_paused():
        return 0   # paused from dashboard — skip claiming, main loop sleeps
    # Even-tempo rate limit: атомарная резервация — реплики не могут вместе
    # превысить минутный бюджет (старый read-then-claim гонялся).
    granted = await reserve_backfill_allowance(BATCH_SIZE)
    if granted is not None and granted <= 0:
        return 0   # rate reached — main loop sleeps, recheck next cycle
    batch = BATCH_SIZE if granted is None else granted
    rows = await _claim_batch(batch)
    if not rows:
        return 0

    log.info("[%s] claimed batch of %d events", WORKER_ID, len(rows))

    # Источники-намерения (vera_chat, perplexity) не эмбеддим — их вектора
    # засоряют семантический поиск. Эмбеддим только события мира.
    # Тела-заглушки («[photo]») и реплики в пару символов тоже: событие
    # остаётся, вектор — шум (vera_shared.text_quality).
    embed_idx = [i for i, r in enumerate(rows)
                 if r.source not in SKIP_EMBED_SOURCES
                 and not is_contentless(r.content_text, r.source)]
    embed_texts = [mask_then_cut(rows[i].content_text, llm_excerpt) for i in embed_idx]
    embed_vectors = await _embed_batch(embed_texts)
    # by event_id, НЕ by position — группировка ниже переупорядочивает rows
    # (single_rows + group-chunks), positional zip() с embeddings был бы багом:
    # embedding события A мог бы приклеиться к triage-результату события B.
    embeddings_by_id: dict[int, list[float] | None] = {r.id: None for r in rows}
    # strict=False сознательно: брокер может вернуть меньше векторов, чем
    # запрошено. Тогда часть событий останется без эмбеддинга (None) и будет
    # доэмбеждена циклом reembed_loop — лучше, чем уронить весь батч триажа.
    for pos, vec in zip(embed_idx, embed_vectors, strict=False):
        embeddings_by_id[rows[pos].id] = vec

    # Групповые telegram-сообщения (супергруппы + легаси Chat) батчатся по
    # TRIAGE_GROUP_BATCH_SIZE в один LLM-вызов — короткие тексты, экономия
    # call-budget под rate limiter. Каналы/личка/остальные источники — как
    # раньше, по одному, каждое сообщение разбирается отдельно.
    # Событие, которое LLM уже опустила в групповом ответе (batch-miss),
    # ретраим одиночно — иначе оно может выпадать из батча вечно.
    group_ids = {r.id for r in rows
                 if r.source == "telegram" and chat_kind(r) == "group"
                 and (r.triage_error or "") != BATCH_MISS_ERROR}
    group_rows = [r for r in rows if r.id in group_ids]
    # Письма рассылок — тоже пачками, но отдельно от чатов и живых сообщений.
    # Письмо длиннее BATCH_EVENT_CHARS пачка обрезала бы сильнее, поэтому оно идёт одно.
    bulk_chunks = chunk_bulk_rows([
        r for r in rows if is_bulk(r) and (r.triage_error or "") != BATCH_MISS_ERROR
        and len(r.content_text or "") <= BATCH_EVENT_CHARS])
    bulk_chunks = [chunk for chunk in bulk_chunks if len(chunk) > 1]
    group_ids |= {r.id for chunk in bulk_chunks for r in chunk}
    single_rows = [r for r in rows if r.id not in group_ids]

    sem = asyncio.Semaphore(CONCURRENCY)
    # Семафор пускает в порядке постановки: сначала всё живое, и одиночное, и пачками, потом остальное.
    units = [(is_live(row), _process_one_with_sem(sem, row)) for row in single_rows]
    units += [(any(map(is_live, chunk)), _process_group_chunk_with_sem(sem, chunk))
              for chunk in chunk_by_job(group_rows) + bulk_chunks]
    units.sort(key=lambda unit: not unit[0])
    nested_results = await asyncio.gather(*(task for _, task in units), return_exceptions=False)
    results = settle([item for sub in nested_results for item in sub], group_ids)

    src_by_id = {r.id: r.source for r in rows}
    row_by_id = {r.id: r for r in rows}
    # Fence: финальный UPDATE матчит только НАШ claim (triage_started_at из
    # RETURNING). Если watchdog вернул событие в pending (и его уже забрала
    # другая реплика) — обработка длилась > STUCK_AFTER_S — наш стейл-результат
    # не затирает чужой; 0 строк = молча уступаем.
    started_by_id = {r.id: r.triage_started_at for r in rows}
    processed = 0
    llm_exhausted = 0
    accepted_ids: list[int] = []
    done_ids: list[int] = []
    fenced_out = 0
    emb_writes: list[tuple[int, list[float]]] = []  # → event_embeddings upsert
    rel_candidates: list[tuple[int, str]] = []       # → rel-extract после коммита триажа
    rel_skipped: Counter[str] = Counter()
    async with get_session() as s:
        for event_id, status, metadata, error in results:
            fence = (EventRow.id == event_id,
                     EventRow.triage_started_at == started_by_id[event_id])
            if status in RETURNED:
                # LLM пул занят / batch-miss — вернём в pending; ошибку пишем,
                # чтобы batch-miss ретраился одиночно (см. group_ids выше)
                res = await s.execute(
                    update(EventRow).where(*fence).values(
                        **_returned_values(row_by_id[event_id], status, error),
                        triage_started_at=None,
                        triage_error=error,
                    )
                )
            elif status == "done":
                res = await s.execute(
                    update(EventRow).where(*fence).values(
                        triage_status="done",
                        triage_metadata=metadata,
                        importance=metadata.get("importance") if metadata else None,
                        nature=metadata.get("nature") if metadata else None,
                        project=metadata.get("project") if metadata else None,
                        triage_started_at=None,
                        triage_error=None,
                        triage_retry_count=0,
                    )
                )
                # Собираем кандидатов на rel-extract — запускаем ПОСЛЕ коммита
                # триажа (иначе фоновая задача читает событие до записи nature/
                # project). Только для high-signal событий (шкала 0-100, порог
                # в config.py) и только если наш результат реально записался
                # (не отфенсен).
                if ((res.rowcount or 0) > 0 and metadata
                        and metadata.get("importance", 0) >= REL_EXTRACT_MIN_IMPORTANCE):
                    row = next((r for r in rows if r.id == event_id), None)
                    skip = rel_extract_skip_reason(row.source, row.metadata_,
                                                   row.content_text) if row else "missing"
                    if skip:
                        rel_skipped[skip] += 1
                    else:
                        rel_candidates.append((event_id, row.content_text))
            else:  # error
                # nature детерминируема по source даже без LLM
                err_nature = NATURE_BY_SOURCE.get(
                    src_by_id.get(event_id, ""), "world_event")
                res = await s.execute(
                    update(EventRow).where(*fence).values(
                        triage_status="error",
                        triage_error=error,
                        nature=err_nature,
                        triage_started_at=None,
                    )
                )
            if (res.rowcount or 0) == 0:
                fenced_out += 1
                continue
            # Только победитель UPDATE может менять производные данные и счётчики.
            accepted_ids.append(event_id)
            if status in RETURNED:
                llm_exhausted += 1
            elif status == "done":
                processed += 1
                done_ids.append(event_id)
            embedding = embeddings_by_id.get(event_id)
            if embedding is not None and status in ("done", "error"):
                emb_writes.append((event_id, embedding))
    if fenced_out:
        log.warning("[%s] %d stale results fenced out (watchdog re-pended mid-run)",
                    WORKER_ID, fenced_out)

    # Эмбеддинги — ОТДЕЛЬНОЙ транзакцией после коммита статусов: одно битое
    # событие в event_embeddings не должно откатывать triage_status всего батча
    # (иначе события зависают в processing до watchdog). Savepoint на строку.
    if emb_writes:
        await write_embeddings(emb_writes)
        # Куски длинных — после вектора события (см. chunks.py).
        body_by_id = {r.id: r.content_text or "" for r in rows}
        await embed_event_chunks([(eid, body_by_id[eid]) for eid, _ in emb_writes])

    # Rel-extract — после коммита триажа, со ссылкой в _bg_tasks (иначе задачу
    # может собрать GC и связи молча потеряются).
    if rel_candidates or rel_skipped:
        log.info("[%s] rel-extract: в работу %d, отсеяно гейтом %s",
                 WORKER_ID, len(rel_candidates), dict(rel_skipped))
    for eid, body in rel_candidates:
        track(asyncio.create_task(_safe_rel_extract(eid, body)))

    # Детерминированный оверрайд project по папкам/аккаунтам — своя
    # транзакция, см. project_override.py.
    if accepted_ids:
        await apply_project_override(accepted_ids)
    # После оверрайда: диспетчер должен увидеть уже окончательный проект.
    for eid in done_ids:
        await try_wake(eid, TRIAGE)

    log.info("[%s] processed: %d done, %d exhausted, %d errors",
             WORKER_ID, processed, llm_exhausted, len(accepted_ids) - processed - llm_exhausted)

    if PACE_BETWEEN_S > 0:
        await asyncio.sleep(PACE_BETWEEN_S)
    return processed


async def main_loop() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await init_engine()
    log.info("[%s] brain-triage worker started, poll=%ss batch=%s concurrency=%s",
             WORKER_ID, POLL_INTERVAL_S, BATCH_SIZE, CONCURRENCY)

    start_background_loops()

    from vera_shared.llm.circuit import llm_cooldown_remaining_s

    from brain_triage.triage_calls import (
        TRIAGE_CAPABILITIES,
        resolve_triage_capability,
    )

    while True:
        # Отметка живости для HEALTHCHECK — в начале КАЖДОЙ итерации, до
        # любых ветвлений: «жив» здесь значит «цикл крутится», в том числе
        # когда очередь пуста или circuit открыт. Зависшая на пуле реплика
        # сюда не возвращается, и это ровно то, что надо поймать.
        beat()
        try:
            # Circuit breaker: не клеймим события, только если капнуты ОБЕ
            # triage-ёмкости (chat:fast и бесплатный фолбэк chat:smart) —
            # иначе события ушли бы в error об заведомый отказ и жгли retry.
            # Пока жива хоть одна — работаем на ней. Спим до ближайшего
            # восстановления кусками ≤60с.
            if await resolve_triage_capability() is None:
                cds = [await llm_cooldown_remaining_s(c) for c in TRIAGE_CAPABILITIES]
                soonest = min(cds)
                log.info("[%s] LLM circuit open (all triage caps; %.0f min left) "
                         "— triage idle", WORKER_ID, soonest / 60)
                await asyncio.sleep(min(soonest, 60))
                continue
            n = await process_pending()
            if n == 0:
                await asyncio.sleep(POLL_INTERVAL_S)
        except Exception as e:
            log.exception("Outer loop error: %s", e)
            await asyncio.sleep(POLL_INTERVAL_S * 2)


if __name__ == "__main__":
    asyncio.run(main_loop())
