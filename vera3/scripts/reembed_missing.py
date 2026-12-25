"""Пересчёт векторов событий пачками с курсором — для пустой event_embeddings.

Ночной дамп не несёт данных event_embeddings (VERA_EXCLUDE): после восстановления
таблица пуста. Фоновый доэмбеддинг триажа (brain_triage.reembed) берёт по
REEMBED_BATCH событий раз в REEMBED_INTERVAL_S и заполнял бы ~470 тыс. строк
неделями. Этот скрипт идёт по events вверх по id пачками, отбирает события по тем же
правилам, что триаж (done, текст не пуст, источник не из SKIP_EMBED_SOURCES, не
заглушка), пишет векторы тем же upsert и после каждой пачки сохраняет курсор.

    python - --estimate < scripts/reembed_missing.py           # сколько событий без вектора
    python - [--batch 64] [--limit N] [--pause 0.5] \\
             [--cursor-file /tmp/reembed_missing.cursor] < scripts/reembed_missing.py

Запуск — в контейнере триажа (там brain_triage и брокер), как backfill_chunks.py:
    docker exec -i vera3-brain-triage-1 python - --estimate < /var/www/vera3/scripts/reembed_missing.py

Перезапуск безопасен: курсор (последний обработанный id) читается из --cursor-file,
события с вектором пропускаются запросом. --start-id перекрывает курсор. Брокер не
ответил на пачку — курсор не двигается, скрипт выходит с кодом 1, повтор продолжит
с того же места. Куски длинных событий — отдельно, после: backfill_chunks.py.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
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


async def embed_batch(picked: list[tuple[int, str]]) -> int | None:
    """Записанных векторов; None — брокер не дал ни одного (повторить пачку)."""
    if not picked:
        return 0
    vectors = await _embed_batch([llm_excerpt(body) for _, body in picked])
    pairs = [(eid, vec) for (eid, _), vec in zip(picked, vectors, strict=True)
             if vec is not None]
    if not pairs:
        return None
    return await write_embeddings(pairs)


async def reembed(after: int, batch: int, limit: int, pause: float,
                  cursor_file: Path | None) -> dict[str, int]:
    seen = written = 0
    started = time.monotonic()
    while seen < limit:
        rows = await fetch_pending(after, min(batch, limit - seen))
        if not rows:
            break
        stored = await embed_batch(select_embeddable(rows))
        if stored is None:
            log.warning("брокер не вернул векторы для пачки после id=%d — стоп, курсор "
                        "не сдвинут", after)
            return {"seen": seen, "written": written, "cursor": after, "failed": 1}
        after = rows[-1][0]
        seen += len(rows)
        written += stored
        save_cursor(cursor_file, after)
        log.info("до id=%d: просмотрено %d, записано %d (%.0f с)", after, seen, written,
                 time.monotonic() - started)
        if pause > 0:
            await asyncio.sleep(pause)
    return {"seen": seen, "written": written, "cursor": after, "failed": 0}


async def run(args: argparse.Namespace) -> dict[str, int]:
    await init_engine()
    cursor_file = Path(args.cursor_file) if args.cursor_file else None
    after = args.start_id if args.start_id is not None else read_cursor(cursor_file)
    if args.estimate:
        return {"pending": await count_pending(after), "cursor": after}
    return await reembed(after, args.batch, args.limit, args.pause, cursor_file)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--estimate", action="store_true")
    ap.add_argument("--batch", type=int, default=64)
    ap.add_argument("--limit", type=int, default=10_000_000)
    ap.add_argument("--pause", type=float, default=0.5)
    ap.add_argument("--start-id", type=int, default=None)
    ap.add_argument("--cursor-file", default="/tmp/reembed_missing.cursor")
    result = asyncio.run(run(ap.parse_args()))
    print(result)
    return 1 if result.get("failed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
