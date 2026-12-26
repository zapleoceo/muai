"""An interrupted recognition returns to the queue at once on a live Postgres."""
from __future__ import annotations

import json
import os

import pytest
import pytest_asyncio
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

os.environ.setdefault("INTERNAL_SECRET", "test-internal-secret")
TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def session(pg_schema_reset, monkeypatch):
    from media_worker import repository as repo
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(TEST_DB_URL)
    async with engine.begin() as c:
        await pg_schema_reset(c)
    maker = async_sessionmaker(engine)
    async with maker.begin() as s:
        s.add(EventRow(source="telegram", source_event_id="m1", category="message", content_text="[photo]",
                       metadata_={"media_kind": "photo", "media_retry_count": 1},
                       occurred_at=utc_naive_now(), received_at=utc_naive_now(), triage_status="media_pending"))
    monkeypatch.setattr(repo, "get_session", maker.begin)
    yield maker
    await engine.dispose()


async def test_released_row_is_claimed_again_without_waiting_for_the_lease(session):
    from media_worker import repository as repo

    [row] = await repo._claim_batch(1)
    assert await repo._claim_batch(1) == []
    await repo._release(row)
    [again] = await repo._claim_batch(1)
    assert again["id"] == row["id"]
    assert again["metadata"]["media_retry_count"] == 1, "an interrupted attempt was counted as a failure"


async def test_a_late_release_keeps_the_lease_of_another_worker(session):
    from media_worker import repository as repo

    [row] = await repo._claim_batch(1)
    await repo._release(row)
    await repo._claim_batch(1)
    await repo._release(row)
    assert await repo._claim_batch(1) == []


async def test_a_finished_or_postponed_row_stays_as_it_is(session):
    from media_worker import repository as repo

    [row] = await repo._claim_batch(1)
    await repo._on_failure(row["id"], row["metadata"], "vision: broker 503")
    await repo._release(row)
    assert await repo._claim_batch(1) == [], "the pause before the retry was dropped"


async def test_release_keeps_the_broker_job_for_the_next_worker(session):
    from media_worker import repository as repo

    [row] = await repo._claim_batch(1)
    await repo._keep_job(row, 77)
    await repo._release(row)
    [again] = await repo._claim_batch(1)
    assert again["metadata"]["media_job_id"] == 77
    with pytest.raises(repo.LeaseLost):
        await repo._keep_job(row, 78)
    await repo._release(again)
    [last] = await repo._claim_batch(1)
    assert last["metadata"]["media_job_id"] == 77


@pytest.mark.parametrize("known", [None, "key-1"])
async def test_a_worker_that_lost_the_lease_submits_nothing(session, monkeypatch, known):
    """The old claim comes back after another worker took the row."""
    from unittest.mock import AsyncMock

    from media_worker import __main__ as mw
    from media_worker import recognize as rec
    from media_worker import repository as repo
    from sqlalchemy import text

    async def change(sql):
        async with session.begin() as s:
            await s.execute(text(sql))

    async def row_now():
        async with session() as s:
            return tuple((await s.execute(text("SELECT content_text, triage_status, metadata FROM events"))).one())

    await change("""UPDATE events SET metadata = metadata || '{"chat_id": 1, "msg_id": 2}'""")
    if known:
        await change("""UPDATE events SET metadata = metadata || '{"media_submit_key": "key-1"}'""")
    monkeypatch.setattr(rec, "_download", AsyncMock(return_value=(b"img", "image/jpeg", None)))
    monkeypatch.setattr(rec, "chat_async", submit := AsyncMock(return_value=("TOTAL", {})))
    monkeypatch.setattr(mw, "try_wake", AsyncMock())
    [old] = await repo._claim_batch(1)
    await repo._release(old)
    [new] = await repo._claim_batch(1)
    before = await row_now()
    await mw._handle_row(old)
    submit.assert_not_awaited()
    assert await row_now() == before
    await mw._handle_row(new)
    assert submit.await_count == 1
    assert (await row_now())[:2] == ("[photo]\n--- recognized photo ---\nTOTAL", "pending")


@pytest.mark.parametrize("kind", ["photo", "voice"])
@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("retries", [0, 2])
async def test_a_lease_lost_during_the_recognition_leaves_the_row_alone(session, monkeypatch, kind, fails, retries):
    """The row goes to another worker while the model works. The late result of the old one changes nothing."""
    from unittest.mock import AsyncMock

    from media_worker import __main__ as mw
    from media_worker import recognize as rec
    from media_worker import repository as repo
    from sqlalchemy import text

    taken = {}

    async def row_now():
        async with session() as s:
            return tuple((await s.execute(text("SELECT content_text, triage_status, triage_error, metadata FROM events"))).one())

    async def model(*_a, **_kw):
        if not taken:
            await repo._release(old)
            [taken["row"]] = await repo._claim_batch(1)
            taken["state"] = await row_now()
        if fails:
            raise RuntimeError("broker 503")
        return "TOTAL"

    async with session.begin() as s:
        await s.execute(text("UPDATE events SET metadata = CAST(:meta AS jsonb)"), {"meta": json.dumps(
            {"chat_id": 1, "msg_id": 2, "media_kind": kind, "media_retry_count": retries})})
    monkeypatch.setattr(rec, "_download", AsyncMock(return_value=(b"data", None, None)))
    monkeypatch.setattr(rec, "_recognize_photo", model)
    monkeypatch.setattr(rec, "_recognize_audio", model)
    monkeypatch.setattr(mw, "try_wake", wake := AsyncMock())
    [old] = await repo._claim_batch(1)
    await mw._handle_row(old)
    assert await row_now() == taken["state"]
    wake.assert_not_awaited()
    await mw._handle_row(taken["row"])
    content, status, _, meta = await row_now()
    assert content.count("TOTAL") == (0 if fails else 1)
    assert status == ("media_pending" if fails and not retries else "pending")
    assert meta["media_retry_count"] == (1 if fails and not retries else retries)


@pytest.mark.parametrize("err,status", [(None, "pending"), ("whisper: 503", "media_pending"), ("whisper: HTTP 403", "pending")])
async def test_a_record_without_a_lease_is_still_finished(session, err, status):
    from media_worker import repository as repo
    from sqlalchemy import text

    async with session() as s:
        ident = await s.scalar(text("SELECT id FROM events"))
    if err:
        await repo._on_failure(ident, {}, err)
    else:
        await repo._on_success(ident, {}, "TOTAL", {})
    async with session() as s:
        assert await s.scalar(text("SELECT triage_status FROM events")) == status


async def test_a_whatsapp_row_goes_through_the_same_queue(session):
    from media_worker import repository as repo
    from sqlalchemy import text

    async with session.begin() as s:
        await s.execute(text("UPDATE events SET source = 'whatsapp', account = 'wa:a'"))
    [row] = await repo._claim_batch(1)
    assert (row["source"], row["source_event_id"], row["account"]) == ("whatsapp", "m1", "wa:a")
    await repo._renew(row)
    await repo._keep_job(row, 77)
    await repo._on_success(row["id"], row["metadata"], "TOTAL", {})
    async with session() as s:
        assert await s.scalar(text("SELECT triage_status FROM events")) == "pending"


async def test_the_queue_takes_old_whatsapp_images_within_the_budget(session, monkeypatch):
    from sqlalchemy import text
    from vera_shared import chat_activity, control, media_requeue, media_whatsapp

    for module in (chat_activity, control, media_requeue, media_whatsapp):
        monkeypatch.setattr(module, "get_session", session.begin)
    async with session.begin() as s:
        await s.execute(text("""UPDATE events SET source = 'whatsapp', triage_status = 'done', metadata =
            CAST('{"media_kind": "image", "chat_kind": "private"}' AS jsonb)"""))
    assert (await media_requeue.top_up(5, False))[1] == 0
    await control.set_control(media_whatsapp.SINCE_KEY, "2100-01-01T00:00:00")
    assert (await media_requeue.top_up(5, False))[1] == 1


async def run_out(session) -> None:
    from sqlalchemy import text

    async with session.begin() as s:
        await s.execute(text("""UPDATE events SET metadata = jsonb_set(metadata, '{media_next_retry_at}',
                                to_jsonb((now() - interval '1 second')::text))"""))


async def test_a_renewed_lease_stays_with_its_owner_and_a_lost_one_does_not(session):
    from media_worker import repository as repo

    [row] = await repo._claim_batch(1)
    await run_out(session)
    await repo._renew(row)
    assert await repo._claim_batch(1) == []
    await run_out(session)
    [new] = await repo._claim_batch(1)
    assert new["died"]
    with pytest.raises(repo.LeaseLost):
        await repo._renew(row)
    with pytest.raises(repo.LeaseLost):
        await repo._on_success(row["id"], row["metadata"], "LATE", {})
    await repo._renew(new)
    await repo._on_success(new["id"], new["metadata"], "TOTAL", {})   # the renewal did not change the owner


async def test_two_copies_never_claim_one_row(session):
    import asyncio

    from media_worker import repository as repo

    for _ in range(20):
        claims = await asyncio.gather(*(repo._claim_batch(1) for _ in range(4)))
        [row] = [row for rows in claims for row in rows]
        assert not row["died"]
        await repo._release(row)


async def test_deaths_spend_the_attempts_and_the_end_is_visible(session, monkeypatch):
    """Every claim dies at once. The model is asked three times at most, and its job stays known for the refill."""
    from unittest.mock import AsyncMock

    from media_worker import __main__ as mw
    from media_worker import repository as repo
    from sqlalchemy import text

    async with session.begin() as s:
        await s.execute(text("UPDATE events SET metadata = metadata - 'media_retry_count'"))
    monkeypatch.setattr(mw, "_process_one", process := AsyncMock())
    monkeypatch.setattr(mw, "try_wake", wake := AsyncMock())
    attempts = 0
    while claimed := await repo._claim_batch(1):
        if claimed[0]["died"]:
            await mw._handle_row(claimed[0])
        else:
            attempts += 1
            assert claimed[0]["metadata"].get("media_retry_count", 0) == attempts - 1
            await repo._keep_job(claimed[0], 77)
        await run_out(session)
    assert attempts == repo.MAX_MEDIA_RETRIES
    process.assert_not_awaited()
    wake.assert_awaited_once()
    async with session() as s:
        status, err, meta = (await s.execute(text("SELECT triage_status, triage_error, metadata FROM events"))).one()
    assert status == "pending" and "cut off" in err
    assert (meta["media_recognition"], meta["media_permanent"], meta["media_job_id"]) == ("failed", False, 77)
    assert "media_lease_id" not in meta


async def test_two_copies_make_one_run_of_the_upkeep(session, monkeypatch):
    """The service and the cron at the same time, and the service again right after."""
    import asyncio

    from vera_shared import control, media_requeue
    from vera_shared.db import advisory

    entered, leave, runs = asyncio.Event(), asyncio.Event(), []

    async def steps(dry_run):
        runs.append(dry_run)
        entered.set()
        await leave.wait()

    monkeypatch.setattr(advisory, "get_engine", lambda: session.kw["bind"])
    monkeypatch.setattr(control, "get_session", session.begin)
    monkeypatch.setattr(media_requeue, "_steps", steps)
    first = asyncio.create_task(media_requeue.run(only_if_due=True))
    await asyncio.wait_for(entered.wait(), 5)
    assert not await media_requeue.run()
    leave.set()
    assert await first
    assert not await media_requeue.run(only_if_due=True)
    assert await media_requeue.run()
    assert runs == [False, False]
