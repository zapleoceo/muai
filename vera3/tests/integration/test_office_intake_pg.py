"""Office intake на живом Postgres: гонка двух ответов и гонка UNIQUE(principal, client_task_id).

SQLite не воспроизводит `SELECT … FOR UPDATE` и реальную конкуренцию транзакций, поэтому
эти гарантии проверяются здесь. Комната `office-pg`, не `main`.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import os

import pytest
import pytest_asyncio
from PIL import Image

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
ROOM = "office-pg"

pytestmark = [
    pytest.mark.skipif(
        not (os.environ.get("RUN_INTEGRATION_TESTS") or os.environ.get("TEST_DATABASE_URL")),
        reason="Set TEST_DATABASE_URL (or RUN_INTEGRATION_TESTS=1)"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


def _principal():
    from vera_shared.office.acl import OfficePrincipal

    return OfficePrincipal(name="vbot", project="Veranda")


async def _create(cid: str = "tg--100-1"):
    from vera_shared.office import intake

    return await intake.create_task(
        _principal(), cid, "Вода", "Заказать воду", {"channel": "telegram", "chat": "-100"},
        {"channel": "telegram", "chat": "-100"})


@pytest.mark.usefixtures("pg_db")
async def test_global_file_quota_serializes_uploads_of_different_tasks(monkeypatch):
    from vera_shared.office import file_repository, images, intake

    content = b"Office concurrency test\n"
    monkeypatch.setattr(file_repository, "MAX_STORED_BYTES", len(content))
    attachment = {"type": "document", "file_id": "test",
                  "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                  "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    made = [await intake.create_task(_principal(), f"quota-{i}", "Quota", "Test only",
        {"channel": "test"}, {"channel": "test"}, attachments=[attachment])
        for i in range(2)]
    result = await asyncio.gather(*[
        images.put_image(_principal(), row["task_id"], 0, content) for row in made],
        return_exceptions=True)
    assert sum(isinstance(r, dict) and r["ready"] for r in result) == 1
    assert sum(isinstance(r, file_repository.StorageFull) for r in result) == 1


@pytest.mark.usefixtures("pg_db")
async def test_concurrent_create_same_client_task_id_makes_one_task():
    from sqlalchemy import func, select
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_office import RoomTaskOriginRow
    from vera_shared.db.models_room import RoomTaskRow

    results = await asyncio.gather(*[_create() for _ in range(6)], return_exceptions=True)
    assert not [r for r in results if isinstance(r, Exception)], results
    assert len({r["task_id"] for r in results}) == 1
    assert sum(1 for r in results if r["created"]) == 1
    async with get_session() as s:
        origins = (await s.execute(select(func.count()).select_from(RoomTaskOriginRow))).scalar()
        rooms = (await s.execute(select(func.count()).select_from(RoomTaskRow))).scalar()
    assert (origins, rooms) == (1, 1)


@pytest.mark.usefixtures("pg_db")
async def test_concurrent_identical_image_uploads_create_one_file_and_request():
    from sqlalchemy import func, select
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_office import OfficeImageRow
    from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
    from vera_shared.office import images, intake

    stream = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(stream, format="PNG")
    content = stream.getvalue()
    made = await intake.create_task(
        _principal(), "tg--100-image", "Image", "Inspect image",
        {"channel": "telegram", "chat": "-100", "message": "image"},
        {"channel": "telegram", "chat": "-100"},
        attachments=[{"type": "photo", "file_id": "photo-1", "mime": "image/png",
                      "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}])
    results = await asyncio.gather(*[
        images.put_image(_principal(), made["task_id"], 0, content)
        for _ in range(6)], return_exceptions=True)
    assert not [r for r in results if isinstance(r, Exception)], results
    assert all(r["ready"] for r in results)
    assert sum(1 for r in results if r["stored"]) == 1
    async with get_session() as s:
        count = (await s.execute(select(func.count()).select_from(OfficeImageRow))).scalar_one()
        tasks = (await s.execute(select(func.count()).select_from(RoomTaskRow).where(
            RoomTaskRow.task_id == made["task_id"]))).scalar_one()
        messages = (await s.execute(select(func.count()).select_from(RoomMessageRow).where(
            RoomMessageRow.task_id == made["task_id"]))).scalar_one()
    assert (count, tasks, messages) == (1, 1, 1)


@pytest.mark.usefixtures("pg_db")
async def test_concurrent_answers_with_different_keys_second_gets_409():
    from sqlalchemy import func, select
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_room import RoomTaskAnswerRow
    from vera_shared.office import intake, repository
    from vera_shared.room import questions, tasks

    made = await _create()
    held = await tasks.claim(room=ROOM, task_id=made["task_id"], agent="claude",
                             lease_seconds=300)
    q = await questions.ask(room=ROOM, task_id=made["task_id"], agent="claude",
                            fencing_token=held["fencing_token"], question="Сколько?")
    async with get_session() as s:
        rev = await repository.revision_of(s, ROOM, made["task_id"])

    async def go(key: str, text: str):
        return await intake.answer(_principal(), made["task_id"], q["qid"], text, rev, key)

    results = await asyncio.gather(go("k1", "Две"), go("k2", "Три"), return_exceptions=True)
    ok = [r for r in results if isinstance(r, dict)]
    failed = [r for r in results if isinstance(r, intake.IntakeConflict)]
    assert len(ok) == 1 and len(failed) == 1, results
    assert failed[0].code == "revision_mismatch"
    async with get_session() as s:
        answers = (await s.execute(select(func.count()).select_from(RoomTaskAnswerRow))).scalar()
    assert answers == 1


@pytest.mark.usefixtures("pg_db")
async def test_answer_commits_atomically_or_not_at_all(monkeypatch):
    from sqlalchemy import func, select
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_office import OfficeAnswerKeyRow
    from vera_shared.db.models_room import (
        RoomMessageRow,
        RoomTaskAnswerRow,
        RoomTaskEventRow,
        RoomTaskQuestionRow,
    )
    from vera_shared.office import intake, repository
    from vera_shared.room import questions, tasks

    made = await _create()
    held = await tasks.claim(room=ROOM, task_id=made["task_id"], agent="claude",
                             lease_seconds=300)
    q = await questions.ask(room=ROOM, task_id=made["task_id"], agent="claude",
                            fencing_token=held["fencing_token"], question="Сколько?")

    async def state() -> tuple[int, ...]:
        async with get_session() as s:
            async def n(model, *where):
                return await s.scalar(select(func.count()).select_from(model).where(*where))
            return (await n(RoomTaskAnswerRow), await n(OfficeAnswerKeyRow),
                    await n(RoomTaskEventRow, RoomTaskEventRow.kind == "answered"),
                    await n(RoomMessageRow, RoomMessageRow.message_id.like("task-a-%")),
                    await n(RoomTaskQuestionRow, RoomTaskQuestionRow.status == "open"))

    async with get_session() as s:
        rev = await repository.revision_of(s, ROOM, made["task_id"])
    assert await state() == (0, 0, 0, 0, 1)
    real = repository.insert_answer_key

    async def boom(*_a, **_k):
        raise RuntimeError("crash before commit")

    monkeypatch.setattr(repository, "insert_answer_key", boom)
    with pytest.raises(RuntimeError, match="crash"):
        await intake.answer(_principal(), made["task_id"], q["qid"], "Две", rev, "k")
    assert await state() == (0, 0, 0, 0, 1)
    monkeypatch.setattr(repository, "insert_answer_key", real)
    done = await intake.answer(_principal(), made["task_id"], q["qid"], "Две", rev, "k")
    again = await intake.answer(_principal(), made["task_id"], q["qid"], "Две", rev, "k")
    assert not done["replayed"] and again["replayed"] and again["revision"] == done["revision"]
    assert await state() == (1, 1, 1, 1, 0)


async def _rows() -> tuple[int, ...]:
    """Источники, карточки, события, сообщения."""
    from sqlalchemy import func, select
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_office import RoomTaskOriginRow
    from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow

    async with get_session() as s:
        return tuple([await s.scalar(select(func.count()).select_from(model)) for model in (
            RoomTaskOriginRow, RoomTaskRow, RoomTaskEventRow, RoomMessageRow)])


@pytest.mark.usefixtures("pg_db")
@pytest.mark.parametrize("step", ["open_in_session", "add_message"])
async def test_failed_step_leaves_nothing_and_retry_creates_one_task(monkeypatch, step):
    from vera_shared.office import intake_create

    real = getattr(intake_create, step)

    async def write_then_fail(*args, **kwargs):
        await real(*args, **kwargs)
        raise RuntimeError("lost step")

    with monkeypatch.context() as broken:
        broken.setattr(intake_create, step, write_then_fail)
        with pytest.raises(RuntimeError, match="lost step"):
            await _create()
    assert await _rows() == (0, 0, 0, 0)
    made, again = await _create(), await _create()
    assert made["created"] and not again["created"] and again["task_id"] == made["task_id"]
    assert await _rows() == (1, 1, 1, 1)


async def _pause_first_message(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Первый запрос останавливается перед сообщением: источник и карточка записаны, не зафиксированы."""
    from vera_shared.office import intake_create

    real, reached, release = intake_create.add_message, asyncio.Event(), asyncio.Event()

    async def pause(*args, **kwargs):
        if not reached.is_set():
            reached.set()
            await release.wait()
            raise RuntimeError("first request failed")
        return await real(*args, **kwargs)

    monkeypatch.setattr(intake_create, "add_message", pause)
    return reached, release


@pytest.mark.usefixtures("pg_db")
async def test_failure_of_first_request_keeps_the_card_of_a_concurrent_retry(monkeypatch):
    reached, release = await _pause_first_message(monkeypatch)
    first = asyncio.create_task(_create())
    await asyncio.wait_for(reached.wait(), 10)
    second = asyncio.create_task(_create())
    done, _ = await asyncio.wait({second}, timeout=0.5)
    assert not done  # ждёт исхода первой транзакции на UNIQUE
    release.set()
    with pytest.raises(RuntimeError, match="first request failed"):
        await first
    made = await asyncio.wait_for(second, 10)
    again = await _create()
    assert made["created"] and again["task_id"] == made["task_id"] and not again["created"]
    assert await _rows() == (1, 1, 1, 1)


@pytest.mark.usefixtures("pg_db")
async def test_request_cancelled_midway_leaves_nothing(monkeypatch):
    reached, _ = await _pause_first_message(monkeypatch)
    first = asyncio.create_task(_create())
    await asyncio.wait_for(reached.wait(), 10)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await _rows() == (0, 0, 0, 0)
    made = await _create()
    assert made["created"] and made["status"] == "open"
    assert await _rows() == (1, 1, 1, 1)
