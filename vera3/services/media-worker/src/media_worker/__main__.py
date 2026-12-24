"""media-worker — recognize photo (vision) + voice/audio (ASR) events.

Picks events with triage_status='media_pending', downloads media via
ingestor-telegram's /media/download, runs recognition, appends extracted
text to content_text, sets triage_status='pending' so normal triage picks
it up. Recognition is best-effort: failures degrade with the placeholder
kept ([photo]/[voice: Ns]), media is never lost.

Split per the ~200-line rule:
  recognize.py   — download + vision + whisper (both via broker)
  repository.py  — claim/lease, success/failure bookkeeping, retry policy
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
from contextlib import suppress

from vera_shared.db.engine import init_engine
from vera_shared.inbox.wake import MEDIA, try_wake
from vera_shared.llm.circuit import llm_cooldown_remaining_s

from media_worker.recognize import _process_one, warm_entity_cache
from media_worker.repository import (
    BATCH,
    _claim_batch,
    _claim_limit,
    _on_failure,
    _on_success,
    _release,
)

log = logging.getLogger("media-worker")
POLL_S = int(os.environ.get("MEDIA_POLL_S", "3"))


async def main_loop() -> None:  # pragma: no cover — glue, pieces unit-tested
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # As PID 1 the worker ignores SIGTERM by default, and a deploy killed it in the middle of a photo.
    with suppress(NotImplementedError):
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    await init_engine()
    log.info("media-worker started, poll=%ss lanes=%s", POLL_S, BATCH)
    await warm_entity_cache()
    # Unlike gather(), a stopped group waits for every lane, so each one gives its row back.
    async with asyncio.TaskGroup() as lanes:
        for _ in range(BATCH):
            lanes.create_task(_lane())


async def _lane() -> None:
    while True:
        await asyncio.sleep(await _turn())


async def _turn() -> float:
    """Recognize one row and return the pause before the next claim. A lane never waits for its neighbours."""
    # An error here must not leave the lane: it would end the worker and cut off the row in the other one.
    try:
        # Circuit breaker: если vision-пул капнут — НЕ клеймим фото (жгли бы
        # retry-бюджет об заведомые «no provider»), но голосовые/аудио идут
        # через отдельный whisper-пул, который не капнут — их продолжаем брать.
        vision_cd = await llm_cooldown_remaining_s("vision")
        if await _claim_limit(1) <= 0:
            return POLL_S   # paused or rate budget spent
        rows = await _claim_batch(1, voice_only=vision_cd > 0)
    except Exception as e:
        log.exception("claim failed: %s", e)
        return POLL_S
    if not rows:
        return POLL_S   # also while vision cools down: a voice may arrive any moment
    try:
        await _handle_row(rows[0])
    except asyncio.CancelledError:
        # The worker is stopping: the next one takes the row at once, not after the lease.
        try:
            await _release(rows[0])
        except Exception as e:
            log.exception("release event %s failed: %s", rows[0]["id"], e)
        raise
    return 0


async def _handle_row(row: dict) -> None:
    """Распознать одно событие и записать итог. Свои исключения не выпускает:
    соседние полосы не должны страдать друг за друга."""
    try:
        append, extra_meta, err = await _process_one(row)
    except Exception as e:
        append, extra_meta, err = "", {}, f"unexpected: {type(e).__name__}: {e}"

    action = "recognized"
    try:
        if err:
            action = await _on_failure(row["id"], row.get("metadata") or {}, err,
                                       carry_meta=extra_meta)
            log.warning("event %s: %s → %s", row["id"], err, action)
        else:
            await _on_success(row["id"], append, extra_meta)
            log.info("event %s: recognized %d chars (%s) → pending",
                     row["id"], len(append),
                     extra_meta.get("media_recognition", "ok"))
    except Exception as e:
        log.exception("finalize event %s failed: %s", row["id"], e)
        return
    # После повтора текста ещё нет: диспетчер вернётся сам по своему сроку.
    if not action.startswith("retry"):
        await try_wake(row["id"], MEDIA)


if __name__ == "__main__":
    with suppress(asyncio.CancelledError):
        asyncio.run(main_loop())
