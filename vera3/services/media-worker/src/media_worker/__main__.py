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
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from vera_shared import media_requeue
from vera_shared.db.engine import init_engine
from vera_shared.inbox.wake import MEDIA, try_wake
from vera_shared.llm.circuit import llm_cooldown_remaining_s

from media_worker.recognize import _job_notes, _process_one, warm_entity_cache
from media_worker.repository import (
    BATCH,
    RENEW_S,
    LeaseLost,
    _claim_batch,
    _claim_limit,
    _on_failure,
    _on_success,
    _release,
    _renew,
)

log = logging.getLogger("media-worker")
POLL_S = int(os.environ.get("MEDIA_POLL_S", "3"))
STOP_GRACE_S = 5.5  # Docker kills 10 s after SIGTERM, the rest is for giving the rows back
STOP_RELEASE_S = 2.0
REQUEUE_CHECK_S = 600.0   # how often to look whether the queue is due for its upkeep


async def main_loop() -> None:  # pragma: no cover — glue, pieces unit-tested
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    stop = asyncio.Event()
    # As PID 1 the worker ignores SIGTERM by default, and a deploy killed it in the middle of a photo.
    with suppress(NotImplementedError):
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    work, stopping = asyncio.create_task(_work(stop)), asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({work, stopping}, return_when=asyncio.FIRST_COMPLETED)
        # Most answers come within these seconds. Without them the photo would wait for the next worker.
        await asyncio.wait({work}, timeout=STOP_GRACE_S)
    finally:
        stopping.cancel()
        work.cancel()   # what is left gives its rows back
        with suppress(asyncio.CancelledError):
            await work


async def _work(stop: asyncio.Event) -> None:
    await init_engine()
    log.info("media-worker started, poll=%ss lanes=%s", POLL_S, BATCH)
    await warm_entity_cache()
    # Unlike gather(), a stopped group waits for every lane, so each one gives its row back.
    async with asyncio.TaskGroup() as lanes:
        for _ in range(BATCH):
            lanes.create_task(_lane(stop))
        lanes.create_task(_upkeep(stop))


async def _upkeep(stop: asyncio.Event) -> None:
    """The sweep and the refill of the queue. The lock and the time of the last run are shared with the script."""
    while not stop.is_set():
        try:
            await media_requeue.run(only_if_due=True)
        except Exception as e:
            log.exception("upkeep of the queue failed: %s", type(e).__name__)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), REQUEUE_CHECK_S)


async def _lane(stop: asyncio.Event) -> None:
    """A stopped lane finishes its row and claims no other."""
    while not stop.is_set():
        pause = await _turn()
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), pause)


async def _claim(*, voice_only: bool) -> list[dict]:
    """A claim cut off around its commit would keep the lease with nobody at work, so it is always finished."""
    claim = asyncio.ensure_future(_claim_batch(1, voice_only=voice_only))
    try:
        return await asyncio.shield(claim)
    except asyncio.CancelledError:
        async with _release_limit():
            await asyncio.wait({claim})
            if not claim.exception():
                for row in claim.result():
                    await _give_back(row)
        raise


@asynccontextmanager
async def _renewed(row: dict) -> AsyncIterator[None]:
    """Hold the lease of a row while it is in work."""
    async def renew() -> None:
        while True:
            await asyncio.sleep(RENEW_S)
            try:
                await _renew(row)
            except LeaseLost:
                return   # the write of the result finds it out and reports it
            except Exception as e:
                log.warning("event %s: lease not renewed: %s", row["id"], type(e).__name__)

    renewal = asyncio.create_task(renew())
    try:
        yield
    finally:
        renewal.cancel()


@asynccontextmanager
async def _release_limit() -> AsyncIterator[None]:
    """A locked row or a silent database must not hold the stop until Docker kills the worker."""
    try:
        async with asyncio.timeout(STOP_RELEASE_S):
            yield
    except TimeoutError:
        log.warning("stop: a row was not given back in %s s, its lease has to run out", STOP_RELEASE_S)


async def _give_back(row: dict) -> None:
    try:
        await _release(row)
    except Exception as e:
        log.exception("release event %s failed: %s", row["id"], e)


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
        rows = await _claim(voice_only=vision_cd > 0)
    except Exception as e:
        log.exception("claim failed: %s", e)
        return POLL_S
    if not rows:
        return POLL_S   # also while vision cools down: a voice may arrive any moment
    try:
        async with _renewed(rows[0]):
            await _handle_row(rows[0])
    except asyncio.CancelledError:
        async with _release_limit():
            await _give_back(rows[0])   # the grace is over: the next worker takes the row at once, not after the lease
        raise
    return 0


async def _handle_row(row: dict) -> None:
    """Распознать одно событие и записать итог. Свои исключения не выпускает:
    соседние полосы не должны страдать друг за друга."""
    meta, action = row.get("metadata") or {}, "recognized"
    died = bool(row.get("died"))
    try:
        try:
            append, extra_meta, err = (("", _job_notes(meta), "the attempt was cut off, its lease ran out") if died
                                       else await _process_one(row))
        except LeaseLost:
            raise
        except Exception as e:
            append, extra_meta, err = "", {}, f"unexpected: {type(e).__name__}: {e}"
        if err:
            action = await _on_failure(row["id"], meta, err, carry_meta=extra_meta, keep_job=died)
            log.warning("event %s: %s → %s", row["id"], err, action)
        else:
            await _on_success(row["id"], meta, append, extra_meta)
            log.info("event %s: recognized %d chars (%s) → pending",
                     row["id"], len(append),
                     extra_meta.get("media_recognition", "ok"))
    except LeaseLost as e:
        log.warning("%s", e)   # the row, its result and the wake-up belong to the other worker
        return
    except Exception as e:
        # The error of the database quotes the parameters of the query, and the text is one of them.
        log.error("finalize event %s failed: %s", row["id"], type(e).__name__)
        return
    # После повтора текста ещё нет: диспетчер вернётся сам по своему сроку.
    if not action.startswith("retry"):
        await try_wake(row["id"], MEDIA)


if __name__ == "__main__":
    asyncio.run(main_loop())
