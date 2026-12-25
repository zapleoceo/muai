"""Пересчёт векторов событий пачками с курсором — для пустой event_embeddings.

Ночной дамп не несёт данных event_embeddings (VERA_EXCLUDE): после восстановления
таблица пуста. Фоновый доэмбеддинг триажа (brain_triage.reembed) берёт по
REEMBED_BATCH событий раз в REEMBED_INTERVAL_S и заполнял бы ~470 тыс. строк
неделями. Этот скрипт идёт по events вверх по id пачками, отбирает события по тем же
правилам, что триаж (done, текст не пуст, источник не из SKIP_EMBED_SOURCES, не
заглушка), пишет векторы тем же upsert и после каждой пачки сохраняет курсор.

    docker exec -i vera3-brain-triage-1 python - < /var/www/vera3/scripts/reembed_missing.py
    docker exec -i vera3-brain-triage-1 python - --pay [--limit 500] [--batch 64] \\
        < /var/www/vera3/scripts/reembed_missing.py

Запуск — в контейнере триажа (там brain_triage и брокер), как backfill_chunks.py.
Векторы платные: без --pay скрипт только печатает, сколько событий ждут и сколько
вызовов уйдёт, и выходит. С --pay печатает то же и работает.

Перезапуск безопасен: события с вектором пропускаются запросом, курсор читается из
--cursor-file (--start-id его перекрывает). Незаписанное повторяется до ATTEMPTS раз,
и сохранённый курсор дальше первого незаписанного события не уходит. Остались такие
события — код возврата 1, следующий запуск начнёт с них. Пачка не дала ни одного
вектора — стоп. Куски длинных событий — отдельно, после: backfill_chunks.py.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import math
import time
from pathlib import Path

from brain_triage.embeddings import write_embeddings
from brain_triage.postprocess import SKIP_EMBED_SOURCES
from brain_triage.triage_calls import _embed_batch
from sqlalchemy import text
from vera_shared.db.engine import allow_longer, get_session, init_engine
from vera_shared.text_chunks import llm_excerpt
from vera_shared.text_quality import is_contentless

log = logging.getLogger("reembed-missing")

#: Проход по всей таблице событий, дольше общего срока запроса.
SCAN_S = 300
#: Сколько раз пробуем одну пачку, считая первый.
ATTEMPTS = 3

_PENDING = """
    SELECT e.id, e.source, e.content_text FROM events e
    WHERE e.id > :after
      AND e.triage_status = 'done'
      AND e.content_text <> ''
      AND e.source <> ALL(:skip)
      AND NOT EXISTS (SELECT 1 FROM event_embeddings m WHERE m.event_id = e.id)
    ORDER BY e.id LIMIT :n
"""

_COUNT = """
    SELECT count(*) FROM events e
    WHERE e.id > :after
      AND e.triage_status = 'done'
      AND e.content_text <> ''
      AND e.source <> ALL(:skip)
      AND NOT EXISTS (SELECT 1 FROM event_embeddings m WHERE m.event_id = e.id)
"""


def read_cursor(path: Path | None) -> int:
    if path is None or not path.is_file():
        return 0
    raw = path.read_text(encoding="utf-8").strip()
    return int(raw) if raw.isdigit() else 0


def save_cursor(path: Path | None, after: int) -> None:
    if path is None:
        return
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(f"{after}\n", encoding="utf-8")
    tmp.replace(path)


def select_embeddable(rows: list[tuple[int, str, str]]) -> list[tuple[int, str]]:
    """События, которым триаж дал бы вектор: заглушки отбрасываются."""
    return [(eid, body) for eid, source, body in rows
            if not is_contentless(body, source)]


async def fetch_pending(after: int, n: int) -> list[tuple[int, str, str]]:
    async with get_session() as s:
        await allow_longer(s, statement_s=SCAN_S)
        rows = (await s.execute(text(_PENDING), {
            "after": after, "n": n, "skip": sorted(SKIP_EMBED_SOURCES)})).all()
    return [(r[0], r[1], r[2] or "") for r in rows]


async def count_pending(after: int) -> int:
    async with get_session() as s:
        await allow_longer(s, statement_s=SCAN_S)
        return int((await s.execute(text(_COUNT), {
            "after": after, "skip": sorted(SKIP_EMBED_SOURCES)})).scalar_one())


async def stored_ids(ids: list[int]) -> set[int]:
    async with get_session() as s:
        rows = await s.execute(
            text("SELECT event_id FROM event_embeddings WHERE event_id = ANY(:ids)"),
            {"ids": ids})
        return {r[0] for r in rows.all()}


async def embed_batch(picked: list[tuple[int, str]], pause: float) -> set[int]:
    """id событий, оставшихся без вектора после ATTEMPTS попыток."""
    missing = dict(picked)
    vectors: dict[int, list[float]] = {}
    for attempt in range(ATTEMPTS):
        if not missing:
            break
        if attempt and pause > 0:
            await asyncio.sleep(pause * 2 ** attempt)
        # Полученный вектор уже оплачен: не записался — повторяем только запись.
        need = [eid for eid in missing if eid not in vectors]
        got = await _embed_batch([llm_excerpt(missing[eid]) for eid in need]) if need else []
        vectors.update({eid: vec for eid, vec in zip(need, got, strict=True) if vec is not None})
        pairs = [(eid, vectors[eid]) for eid in missing if eid in vectors]
        if pairs:
            await write_embeddings(pairs)
            for eid in await stored_ids([eid for eid, _ in pairs]):
                missing.pop(eid, None)
    return set(missing)


async def reembed(after: int, batch: int, limit: int, pause: float,
                  cursor_file: Path | None) -> dict[str, int]:
    seen = written = failed = 0
    cursor = after   # сохраняемый: стоит перед первым незаписанным событием
    started = time.monotonic()
    while seen < limit:
        rows = await fetch_pending(after, min(batch, limit - seen))
        if not rows:
            break
        picked = select_embeddable(rows)
        missing = await embed_batch(picked, pause)
        after = rows[-1][0]
        seen += len(rows)
        written += len(picked) - len(missing)
        if not failed:
            cursor = min(missing) - 1 if missing else after
            save_cursor(cursor_file, cursor)
        failed += len(missing)
        log.info("до id=%d: просмотрено %d, записано %d, не записано %d (%.0f с)",
                 after, seen, written, failed, time.monotonic() - started)
        if picked and len(missing) == len(picked):
            log.warning("пачка не дала ни одного вектора — стоп, курсор %d", cursor)
            break
        if pause > 0:
            await asyncio.sleep(pause)
    return {"seen": seen, "written": written, "cursor": cursor, "failed": failed}


def plan(pending: int, limit: int, batch: int) -> dict[str, int]:
    """Верхняя оценка: заглушки, которым вектор не нужен, запрос не отличает."""
    events = min(pending, limit)
    calls = math.ceil(events / batch)
    return {"pending": pending, "events": events, "paid_calls": calls,
            "paid_calls_max": calls * ATTEMPTS}


async def run(args: argparse.Namespace) -> dict[str, int]:
    await init_engine()
    cursor_file = Path(args.cursor_file) if args.cursor_file else None
    after = args.start_id if args.start_id is not None else read_cursor(cursor_file)
    planned = plan(await count_pending(after), args.limit, args.batch)
    print(f"После id={after} ждут вектора: {planned['pending']}. Возьмём {planned['events']}, "
          f"платных вызовов: {planned['paid_calls']}, с повторами не больше "
          f"{planned['paid_calls_max']}.", flush=True)
    if not args.pay:
        print("Ничего не запущено. Запуск — с ключом --pay.")
        return {"failed": 0}
    return await reembed(after, args.batch, args.limit, args.pause, cursor_file)


def positive(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError("нужно целое больше нуля")
    return value


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--pay", action="store_true", help="разрешить платные вызовы")
    ap.add_argument("--batch", type=positive, default=64)
    ap.add_argument("--limit", type=positive, default=500)
    ap.add_argument("--pause", type=float, default=0.5)
    ap.add_argument("--start-id", type=int, default=None)
    ap.add_argument("--cursor-file", default="/tmp/reembed_missing.cursor")
    result = asyncio.run(run(ap.parse_args()))
    print(result)
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
