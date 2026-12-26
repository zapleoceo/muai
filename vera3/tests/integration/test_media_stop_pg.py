"""A real media-worker process, a real SIGTERM and a live Postgres. The broker and the ingestor are local doubles."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import signal
import sys
import threading
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from sqlalchemy import text
from vera_shared.db.models import EventRow
from vera_shared.llm import (
    agent_registry,  # noqa: F401 - its table is part of the schema
)
from vera_shared.timeutil import utc_naive_now

os.environ.setdefault("INTERNAL_SECRET", "test-internal-secret")
TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


class Outside:
    """Jobs are ready `answer_s` after the submit and stay known until `jobs` is cleared."""

    def __init__(self) -> None:
        self.jobs: dict[int, float] = {}
        self.keys: dict[str, int] = {}
        self.cancelled: set[int] = set()
        self.bad_poll = False   # a proxy page instead of the job
        self.submits, self.posts, self.answer_s = 0, 0, 1.0
        self.accept_answer = ""   # "slow" or "lost": the job is created, but the worker does not learn it
        outside = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, body: dict, status: int = 200) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                with suppress(OSError):   # the worker stopped waiting
                    self.wfile.write(data)

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/media/download":
                    return self._reply({"b64": base64.b64encode(b"img").decode(), "mime": "image/jpeg"})
                if not self.path.startswith("/v1/jobs"):
                    return self._reply({"count": 0})
                outside.posts += 1
                key = self.headers["Idempotency-Key"]
                ident = outside.keys.get(key)
                if ident not in outside.jobs:   # the broker forgets a key together with its job
                    outside.submits += 1
                    ident = outside.keys[key] = outside.submits
                    outside.jobs[ident] = time.monotonic() + outside.answer_s
                if outside.accept_answer == "slow":
                    time.sleep(30)
                if outside.accept_answer == "lost":
                    return self._reply({"detail": "bad gateway"}, 502)
                return self._reply({"job_id": ident, "poll_after_s": 5}, 202)

            def do_GET(self) -> None:
                url = urlsplit(self.path)
                ident = int(url.path.rsplit("/", 1)[1])
                if outside.bad_poll:
                    return self._reply([])
                if ident in outside.cancelled:
                    return self._reply({"status": "cancelled"})
                ready = outside.jobs.get(ident)
                if ready is None:
                    return self._reply({"detail": "not found"}, 404)
                left = ready - time.monotonic()
                wait = float(parse_qs(url.query).get("wait", ["0"])[0])
                time.sleep(max(0.0, min(left, wait)))
                if left > wait:
                    return self._reply({"status": "pending"})
                return self._reply({"status": "done", "text": "TOTAL", "provider": "gemini", "model": "m"})

            def log_message(self, *_) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"


@pytest_asyncio.fixture
async def outside():
    double = Outside()
    yield double
    double.server.shutdown()


@pytest_asyncio.fixture
async def db(pg_schema_reset):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(TEST_DB_URL)
    async with engine.begin() as c:
        await pg_schema_reset(c)
        await c.execute(text("CREATE TABLE IF NOT EXISTS app_control "
                             "(key TEXT PRIMARY KEY, value TEXT, updated_at TIMESTAMPTZ DEFAULT now())"))
        await c.execute(text("DELETE FROM app_control"))
        # The upkeep of the queue is not due: these photos belong to no chat, and it would sweep them away.
        await c.execute(text("INSERT INTO app_control (key, value) VALUES ('media_requeue_at', :now)"),
                        {"now": utc_naive_now().isoformat()})
    maker = async_sessionmaker(engine)
    yield maker
    await engine.dispose()


async def photos(db, count: int) -> None:
    async with db.begin() as s:
        for n in range(count):
            s.add(EventRow(source="telegram", source_event_id=f"m{n}", category="message", content_text="[photo]",
                           metadata_={"media_kind": "photo", "chat_id": 1, "msg_id": n + 1},
                           occurred_at=utc_naive_now(), received_at=utc_naive_now(), triage_status="media_pending"))


async def states(db) -> list[tuple[str, bool, int | None, int]]:
    """Status, has a lease, broker job, how many texts were added; the newest photo first."""
    async with db() as s:
        rows = await s.execute(text("""
            SELECT triage_status, metadata ? 'media_next_retry_at', CAST(metadata->>'media_job_id' AS int),
                   (length(content_text) - length(replace(content_text, 'TOTAL', ''))) / 5
            FROM events ORDER BY id DESC"""))
        return [tuple(row) for row in rows]


async def start(outside: Outside):
    env = {**os.environ, "DATABASE_URL": TEST_DB_URL, "INTERNAL_SECRET": "x", "TELEGRAM_TOOLS_URL": outside.url,
           "BROKER_URL": outside.url, "BROKER_PROJECT_KEY": "aib_prj_test", "MEDIA_POLL_S": "1", "NO_PROXY": "*"}
    # MEDIA_TEST_PREFIX="unshare --pid --fork --kill-child" runs the worker as PID 1, as Docker does.
    prefix = os.environ.get("MEDIA_TEST_PREFIX", "").split()
    return await asyncio.create_subprocess_exec(*prefix, sys.executable, "-m", "media_worker", env=env)


async def terminate(process) -> None:
    """The signal goes to the worker itself, not to its wrapper."""
    pid = process.pid
    if os.environ.get("MEDIA_TEST_PREFIX"):
        with open(f"/proc/{pid}/task/{pid}/children") as children:
            pid = int(children.read().split()[0])
    os.kill(pid, signal.SIGTERM)


async def until(check, limit_s: float = 25.0) -> None:
    async with asyncio.timeout(limit_s):
        while not await check():
            await asyncio.sleep(0.05)


async def test_photos_in_work_are_finished_before_the_stop(db, outside):
    outside.answer_s = 4.0
    await photos(db, 3)
    worker = await start(outside)
    try:
        async def both_noted():
            return sum(job is not None for _, _, job, _ in await states(db)) == 2
        await until(both_noted)
        stopped = time.monotonic()
        await terminate(worker)
        await asyncio.sleep(1)
        await terminate(worker)
        assert await asyncio.wait_for(worker.wait(), 9) == 0
        assert time.monotonic() - stopped > 2, "the second signal cut the grace"
    finally:
        if worker.returncode is None:
            worker.kill()
    assert outside.submits == 2
    # The lease mark stays on a finished row, the status keeps it out of the queue.
    assert await states(db) == [("pending", True, None, 1), ("pending", True, None, 1),
                                ("media_pending", False, None, 0)]


@pytest.mark.parametrize("fate,submits", [("known", 2), ("forgotten", 4), ("cancelled", 4)])
async def test_the_next_worker_takes_the_answer_of_the_same_jobs(db, outside, fate, submits):
    outside.answer_s = 12.0
    await photos(db, 2)
    first = await start(outside)
    second = None
    try:
        async def both_noted():
            return sum(job is not None for _, _, job, _ in await states(db)) == 2
        await until(both_noted)
        stopped = time.monotonic()
        await terminate(first)
        assert await asyncio.wait_for(first.wait(), 9) == 0
        assert 5 < time.monotonic() - stopped < 9, "Docker kills after 10 s"
        assert sorted(await states(db)) == [("media_pending", False, 1, 0), ("media_pending", False, 2, 0)]
        if fate != "known":
            outside.answer_s = 0.5
        if fate == "forgotten":
            outside.jobs.clear()
        if fate == "cancelled":
            outside.cancelled = {1, 2}
        second = await start(outside)

        async def finished():
            return [row[0] for row in await states(db)] == ["pending", "pending"]
        await until(finished)
    finally:
        for worker in filter(None, (first, second)):
            if worker.returncode is None:
                worker.kill()
    assert outside.submits == submits
    async with db() as s:
        assert not await s.scalar(text("SELECT count(*) FROM events WHERE metadata ? 'media_retry_count'"))
    assert [(job, texts) for _, _, job, texts in await states(db)] == [(None, 1), (None, 1)]


@pytest.mark.parametrize("how", ["SIGTERM", "SIGKILL", "lost answer"])
async def test_accepted_job_whose_answer_was_lost_is_submitted_once(db, outside, how):
    outside.accept_answer = "lost" if how == "lost answer" else "slow"
    await photos(db, 1)
    first = await start(outside)
    second = None
    try:
        async def reached():
            async with db() as s:
                return outside.submits == 1 and (how != "lost answer" or await s.scalar(
                    text("SELECT metadata ? 'media_retry_count' FROM events")))
        await until(reached)
        if how == "SIGTERM":
            await terminate(first)
            assert await asyncio.wait_for(first.wait(), 9) == 0
        else:
            first.kill()
            await first.wait()
            # The lease or the pause before the retry runs out.
            async with db.begin() as s:
                await s.execute(text("UPDATE events SET metadata = metadata - 'media_next_retry_at'"))
        outside.accept_answer = ""
        second = await start(outside)
        if how == "SIGKILL":
            async def counted():
                async with db() as s:
                    return await s.scalar(text("SELECT metadata ? 'media_retry_count' FROM events"))
            await until(counted)
            async with db.begin() as s:   # the pause before the retry runs out
                await s.execute(text("UPDATE events SET metadata = metadata - 'media_next_retry_at'"))

        async def finished():
            return [row[0] for row in await states(db)] == ["pending"]
        await until(finished)
    finally:
        for worker in filter(None, (first, second)):
            if worker.returncode is None:
                worker.kill()
    assert (outside.submits, outside.posts) == (1, 2)
    assert [(job, texts) for _, _, job, texts in await states(db)] == [(None, 1)]
    async with db() as s:
        spent, key = (await s.execute(text(
            "SELECT metadata->>'media_retry_count', metadata->>'media_submit_key' FROM events"))).one()
    assert (spent, key) == (None if how == "SIGTERM" else "1", None)


@pytest.mark.parametrize("noted", [True, False])
async def test_unsaved_job_and_failed_poll_still_mean_one_job(db, outside, noted):
    """The database refuses the note about the job, then the poll fails. The retry has its id, or only its key."""
    outside.bad_poll = True
    await photos(db, 1)
    async with db.begin() as s:
        await s.execute(text("""
            CREATE OR REPLACE FUNCTION refuse_note() RETURNS trigger LANGUAGE plpgsql AS
            $$ BEGIN RAISE EXCEPTION 'no note'; END $$"""))
        await s.execute(text("""
            CREATE TRIGGER refuse_note BEFORE UPDATE ON events FOR EACH ROW
            WHEN (NEW.metadata ? 'media_job_id' AND NOT NEW.metadata ? 'media_retry_count')
            EXECUTE FUNCTION refuse_note()"""))
    worker = await start(outside)
    try:
        async def failed():
            async with db() as s:
                return await s.scalar(text("SELECT metadata ? 'media_retry_count' FROM events"))
        await until(failed)
        async with db.begin() as s:
            kept = (await s.execute(text("SELECT metadata->>'media_job_id', metadata ? 'media_submit_key' FROM events"))).one()
            assert tuple(kept) == ("1", True)
            outside.bad_poll = False
            gone = "" if noted else " - 'media_job_id'"
            await s.execute(text(f"UPDATE events SET metadata = metadata - 'media_next_retry_at'{gone}"))

        async def finished():
            return [row[0] for row in await states(db)] == ["pending"]
        await until(finished)
    finally:
        worker.kill()
        await worker.wait()
        async with db.begin() as s:
            await s.execute(text("DROP FUNCTION refuse_note() CASCADE"))
    assert outside.submits == 1
    assert [(job, texts) for _, _, job, texts in await states(db)] == [(None, 1)]


async def test_a_locked_row_does_not_hold_the_stop(db, outside):
    outside.answer_s = 30.0
    await photos(db, 2)
    worker = await start(outside)
    try:
        async def both_noted():
            return sum(job is not None for _, _, job, _ in await states(db)) == 2
        await until(both_noted)
        async with db.begin() as s:
            await s.execute(text("SELECT id FROM events WHERE metadata->>'media_job_id' = '1' FOR UPDATE"))
            stopped = time.monotonic()
            await terminate(worker)
            assert await asyncio.wait_for(worker.wait(), 15) == 0
            assert time.monotonic() - stopped < 9.5, "Docker kills after 10 s"
    finally:
        if worker.returncode is None:
            worker.kill()
    # Only the locked row waits for its lease, the other one is free at once.
    assert sorted(await states(db)) == [("media_pending", False, 2, 0), ("media_pending", True, 1, 0)]


async def test_a_stop_during_the_claim_never_keeps_the_lease(db, monkeypatch):
    """The signal comes at a random moment around the commit of the claim."""
    from unittest.mock import AsyncMock

    from media_worker import __main__ as mw
    from media_worker import repository as repo

    monkeypatch.setattr(repo, "get_session", db.begin)
    monkeypatch.setattr(mw, "STOP_GRACE_S", 0)   # the harshest case: the claim is cancelled at once
    monkeypatch.setattr(mw, "llm_cooldown_remaining_s", AsyncMock(return_value=0))
    monkeypatch.setattr(mw, "_claim_limit", AsyncMock(return_value=1))

    async def stuck(_row):
        await asyncio.Event().wait()

    monkeypatch.setattr(mw, "_process_one", stuck)
    for name in ("init_engine", "warm_entity_cache", "_upkeep"):
        monkeypatch.setattr(mw, name, AsyncMock())
    await photos(db, 2)
    kept = 0
    for n in range(int(os.environ.get("MEDIA_TEST_STOPS", "40"))):
        loop = asyncio.get_running_loop()
        loop.call_later(0.0001 * (n % 100), os.kill, os.getpid(), signal.SIGTERM)
        # A signal that comes before the handler must not end the test run.
        loop.add_signal_handler(signal.SIGTERM, lambda: None)
        with suppress(asyncio.CancelledError):
            worker = asyncio.create_task(mw.main_loop())
            await asyncio.wait({worker}, timeout=2)
            worker.cancel()
            await worker
        if any(lease for _, lease, _, _ in await states(db)):
            kept += 1
            async with db.begin() as s:
                await s.execute(text("UPDATE events SET metadata = metadata - 'media_next_retry_at'"))
    loop.remove_signal_handler(signal.SIGTERM)
    assert kept == 0
