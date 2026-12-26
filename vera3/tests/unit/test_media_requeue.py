"""vera_shared/media_requeue.py — одна политика на уборку, пересмотр и доливку очереди.

Раньше отбор жил условиями SQL в кроне и был копией питоновского денилиста
названий чатов. Тесты держат главное: в очередь не попадает то, что политика
не пропускает, а пропущенное «нет участия» возвращается, когда участие
появилось.
"""
from __future__ import annotations

import importlib.util
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from vera_shared import chat_activity, control, media_requeue, media_whatsapp
from vera_shared.db.models import EventRow, UsageLogRow

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "media_requeue.py"
_T0 = datetime(2026, 8, 27, 9, 0)


@pytest.fixture
def requeue():
    return media_requeue


@pytest.fixture(autouse=True)
def _clean_cache():
    chat_activity.forget()
    yield
    chat_activity.forget()


async def _event(get_session, *, chat_id, chat_kind, media_kind, status,
                 direction="received", recognition=None, skip_reason=None,
                 error=None, permanent=None, tag="", occurred_at=None, source="telegram"):
    from vera_shared.db.models import EventRow
    meta = {"chat_id": chat_id, "chat_kind": chat_kind,
            "media_kind": media_kind, "direction": direction}
    if chat_kind == "group":
        meta["chat_type"] = "chat"
    if recognition:
        meta["media_recognition"] = recognition
    if skip_reason:
        meta["media_skip_reason"] = skip_reason
    if permanent is not None:
        meta["media_permanent"] = "true" if permanent else "false"
    async with get_session() as s:
        row = EventRow(
            source=source,
            source_event_id=f"tg:{chat_id}:{media_kind}:{status}:{tag}",
            category="message", content_text="[photo]",
            occurred_at=occurred_at or _T0,
            metadata_=meta, triage_status=status, triage_error=error,
        )
        s.add(row)


async def _status(get_session, source_event_id):
    from sqlalchemy import select
    from vera_shared.db.models import EventRow
    async with get_session() as s:
        row = (await s.execute(
            select(EventRow).where(EventRow.source_event_id == source_event_id)
        )).scalar_one()
        return row.triage_status, (row.metadata_ or {}).get("media_skip_reason")


def _wire(mp, requeue, sqlite_db):
    mp.setattr(requeue, "get_session", sqlite_db)
    for module in (chat_activity, control, media_whatsapp):
        mp.setattr(module, "get_session", sqlite_db)


@pytest.mark.asyncio
async def test_measure_only_counts_media_eligible_for_telegram_worker(sqlite_db, requeue, monkeypatch):
    _wire(monkeypatch, requeue, sqlite_db)
    for source, chat in (("telegram", 201), ("whatsapp", 202)):
        await _event(sqlite_db, source=source, chat_id=chat, chat_kind="private",
                     media_kind="image", status="done", recognition="failed")
    assert await requeue.measure(min_own=5, dry_run=True) == (1, 1)


@pytest.mark.asyncio
async def test_pending_of_the_worker_uses_the_capacity_and_foreign_does_not(sqlite_db, requeue, monkeypatch):
    _wire(monkeypatch, requeue, sqlite_db)
    monkeypatch.setattr(requeue, "TARGET", 2)
    for source, chat_id in (("zalo", 102), ("whatsapp", 104)):
        await _event(sqlite_db, source=source, chat_id=chat_id, media_kind="image",
                     chat_kind="private", status="media_pending")
    await _event(sqlite_db, chat_id=103, media_kind="photo", chat_kind="private", status="done")
    assert await requeue.top_up(min_own=5, dry_run=False) == (1, 1, 0)
    assert await _status(sqlite_db, "tg:102:image:media_pending:") == ("media_pending", None)
    assert await _status(sqlite_db, "tg:103:photo:done:") == ("media_pending", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["sweep", "revisit"])
async def test_telegram_queue_preserves_whatsapp_images(sqlite_db, requeue, monkeypatch, step):
    """The participation behind these two steps is counted for Telegram only."""
    _wire(monkeypatch, requeue, sqlite_db)
    status = "media_pending" if step == "sweep" else "done"
    reason = "no_participation" if step == "revisit" else None
    for source, chat_id in (("telegram", 101), ("whatsapp", 102)):
        await _event(sqlite_db, source=source, chat_id=chat_id, media_kind="image",
                     chat_kind="channel" if step == "sweep" else "private",
                     status=status, skip_reason=reason)

    await getattr(requeue, step)(min_own=5, dry_run=False)

    assert await _status(sqlite_db, f"tg:102:image:{status}:") == (status, reason)
    expected = ("pending", "channel") if step == "sweep" else ("media_pending", None)
    assert await _status(sqlite_db, f"tg:101:image:{status}:") == expected


@pytest.mark.asyncio
async def test_top_up_takes_private_whatsapp_images_only(sqlite_db, requeue, monkeypatch):
    """Failed and never tried ones. Audio waits for a decision, a group has no known participation."""
    _wire(monkeypatch, requeue, sqlite_db)
    cases = [(1, "image", "private", "failed", False), (2, "image", "private", None, None),
             (3, "audio", "private", "failed", False), (4, "image", "group", None, None),
             (5, "image", "private", "failed", True), (6, "image", "private", "ok_broker", None)]
    for chat_id, kind, chat_kind, recognition, permanent in cases:
        await _event(sqlite_db, source="whatsapp", chat_id=chat_id, media_kind=kind, chat_kind=chat_kind,
                     status="done", recognition=recognition, permanent=permanent)
    assert await requeue.top_up(min_own=5, dry_run=False) == (0, 0, 0)   # off until it has a start time
    await control.set_control(media_whatsapp.SINCE_KEY, "2020-01-01T00:00:00")
    await requeue.top_up(min_own=5, dry_run=False)
    taken = {chat_id for chat_id, kind, *_ in cases
             if (await _status(sqlite_db, f"tg:{chat_id}:{kind}:done:"))[0] == "media_pending"}
    assert taken == {1, 2}


@pytest.mark.asyncio
@pytest.mark.parametrize(("spent", "queued", "old", "new"), [(0.0, 0, 2, 1), (0.98, 0, 0, 1), (0.0, 1, 1, 1)])
async def test_old_whatsapp_images_stop_at_their_budget(sqlite_db, requeue, monkeypatch, spent, queued, old, new):
    """The money already spent and what still waits in the queue both count. New images are not limited here."""
    _wire(monkeypatch, requeue, sqlite_db)
    monkeypatch.setattr(media_whatsapp, "OLD_BUDGET_USD", 1.0)
    monkeypatch.setattr(media_whatsapp, "WORST_USD", 0.4)
    await control.set_control(media_whatsapp.SINCE_KEY, "2026-12-26T00:00:00")
    for chat_id in range(1, 6):
        await _event(sqlite_db, source="whatsapp", chat_id=chat_id, media_kind="image", chat_kind="private",
                     status="media_pending" if chat_id == 5 and queued else "done",
                     recognition="ok_broker" if chat_id == 5 and not queued else None,
                     occurred_at=datetime(2026, 12, 27 if chat_id == 1 else 1))
    async with sqlite_db() as s:
        rows = (await s.execute(select(EventRow).order_by(EventRow.id))).scalars().all()
        s.add(UsageLogRow(provider="p", model="m", capability="vision", tokens_in=1, tokens_out=1, success=True,
                          cost_usd=spent, workflow="media_vision", event_id=rows[-1].id))
        await s.commit()

    await requeue.top_up(min_own=5, dry_run=False)

    async with sqlite_db() as s:
        taken = [row.occurred_at.day == 27 for row in (await s.execute(select(EventRow).where(
            EventRow.triage_status == "media_pending"))).scalars()]
    assert (taken.count(False) - queued, taken.count(True)) == (old, new)


class TestSweep:
    @pytest.mark.asyncio
    async def test_drops_channel_photos_from_the_queue(self, sqlite_db, requeue):
        await _event(sqlite_db, chat_id=1, chat_kind="channel",
                     media_kind="photo", status="media_pending")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            dropped = await requeue.sweep(min_own=5, dry_run=False)
        assert dropped == {"channel": 1}
        assert await _status(sqlite_db, "tg:1:photo:media_pending:") == \
            ("pending", "channel")

    @pytest.mark.asyncio
    async def test_drops_groups_without_participation(self, sqlite_db, requeue):
        """«Быть Или»: 1792 автора, ни одного своего сообщения."""
        await _event(sqlite_db, chat_id=2, chat_kind="group",
                     media_kind="photo", status="media_pending")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            dropped = await requeue.sweep(min_own=5, dry_run=False)
        assert dropped == {"no_participation": 1}

    @pytest.mark.asyncio
    async def test_private_activity_does_not_count_for_same_numbered_group(self, sqlite_db, requeue):
        await _event(sqlite_db, chat_id=21, chat_kind="group",
                     media_kind="photo", status="media_pending")
        await _event(sqlite_db, chat_id=21, chat_kind="private", media_kind=None,
                     status="done", direction="sent")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            assert await requeue.sweep(min_own=1, dry_run=False) == {"no_participation": 1}

    @pytest.mark.asyncio
    async def test_keeps_real_correspondence(self, sqlite_db, requeue):
        await _event(sqlite_db, chat_id=3, chat_kind="group",
                     media_kind="photo", status="media_pending")
        for i in range(6):
            await _event(sqlite_db, chat_id=3, chat_kind="group", media_kind=None,
                         status="done", direction="sent", tag=str(i))
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            dropped = await requeue.sweep(min_own=5, dry_run=False)
        assert dropped == {}
        assert (await _status(sqlite_db, "tg:3:photo:media_pending:"))[0] == \
            "media_pending"

    @pytest.mark.asyncio
    async def test_voice_survives_anywhere(self, sqlite_db, requeue):
        await _event(sqlite_db, chat_id=4, chat_kind="channel",
                     media_kind="voice", status="media_pending")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            assert await requeue.sweep(min_own=5, dry_run=False) == {}

    @pytest.mark.asyncio
    async def test_dry_run_changes_nothing(self, sqlite_db, requeue):
        await _event(sqlite_db, chat_id=5, chat_kind="channel",
                     media_kind="photo", status="media_pending")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            dropped = await requeue.sweep(min_own=5, dry_run=True)
        assert dropped == {"channel": 1}
        assert (await _status(sqlite_db, "tg:5:photo:media_pending:"))[0] == \
            "media_pending"


class TestRevisit:
    @pytest.mark.asyncio
    async def test_participation_appeared_photo_comes_back(self, sqlite_db, requeue):
        """Решение принимается по данным, а данные меняются."""
        await _event(sqlite_db, chat_id=6, chat_kind="group", media_kind="photo",
                     status="done", skip_reason="no_participation")
        for i in range(7):
            await _event(sqlite_db, chat_id=6, chat_kind="group", media_kind=None,
                         status="done", direction="sent", tag=str(i))
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            assert await requeue.revisit(min_own=5, dry_run=False) == 1
        status, reason = await _status(sqlite_db, "tg:6:photo:done:")
        assert status == "media_pending" and reason is None

    @pytest.mark.asyncio
    async def test_still_silent_stays_skipped(self, sqlite_db, requeue):
        await _event(sqlite_db, chat_id=7, chat_kind="group", media_kind="photo",
                     status="done", skip_reason="no_participation")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            assert await requeue.revisit(min_own=5, dry_run=False) == 0

    @pytest.mark.asyncio
    async def test_channel_skips_are_never_revisited(self, sqlite_db, requeue):
        """Канал каналом и останется — пересматривать нечего."""
        await _event(sqlite_db, chat_id=8, chat_kind="channel", media_kind="photo",
                     status="done", skip_reason="channel")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            assert await requeue.revisit(min_own=5, dry_run=False) == 0


class TestTopUp:
    @pytest.mark.asyncio
    async def test_only_policy_approved_failures_come_back(self, sqlite_db, requeue):
        # провал в канале — доливать нельзя, политика его больше не пропускает
        await _event(sqlite_db, chat_id=9, chat_kind="channel", media_kind="photo",
                     status="done", recognition="failed")
        # провал в личке — доливаем
        await _event(sqlite_db, chat_id=10, chat_kind="private", media_kind="photo",
                     status="done", recognition="failed")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            was, added, rejected = await requeue.top_up(min_own=5, dry_run=False)
        # rejected=0, а не 1: канал теперь отсекается ещё в SQL и до
        # `_verdicts` не доходит — окно LIMIT на него не тратится
        assert (was, added, rejected) == (0, 1, 0)
        assert (await _status(sqlite_db, "tg:10:photo:done:"))[0] == "media_pending"
        assert (await _status(sqlite_db, "tg:9:photo:done:"))[0] == "done"

    @pytest.mark.asyncio
    async def test_eligible_failure_is_found_behind_a_wall_of_rejects(self, sqlite_db, requeue):
        """Ровно голодание 12.09.2026: окно LIMIT забито свежими провалами из
        чатов без участия владельца, а подходящий провал старше и лежит за
        окном. Доливка добирала 11 из 546, очередь стояла на ~250."""
        old = _T0 - timedelta(days=30)
        await _event(sqlite_db, chat_id=30, chat_kind="private", media_kind="photo",
                     status="done", recognition="failed", occurred_at=old)
        for i in range(6):      # свежие, без участия — раньше съедали всё окно
            await _event(sqlite_db, chat_id=31, chat_kind="group", media_kind="photo",
                         status="done", recognition="failed", tag=str(i))
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            mp.setattr(requeue, "TARGET", 1)      # need=1 → окно на 2 строки
            _was, added, rejected = await requeue.top_up(min_own=5, dry_run=False)
        assert added == 1
        assert rejected == 0
        assert (await _status(sqlite_db, "tg:30:photo:done:"))[0] == "media_pending"

    @pytest.mark.asyncio
    async def test_permanent_failures_are_not_retried(self, sqlite_db, requeue):
        await _event(sqlite_db, chat_id=11, chat_kind="private", media_kind="photo",
                     status="done", recognition="failed", permanent=True,
                     error="Could not find the input entity for PeerUser")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            _was, added, _rejected = await requeue.top_up(min_own=5, dry_run=False)
        assert added == 0

    @pytest.mark.asyncio
    async def test_permanence_survives_triage_wiping_triage_error(self, sqlite_db, requeue):
        """Ровно баг 02.09: метка жила в triage_error, а триаж на успехе
        ставит его в NULL. К моменту доливки признака уже не было, и 468
        событий с несуществующими файлами возвращались в очередь каждые три
        часа — вечно. Признак обязан лежать там, где триаж не пишет."""
        await _event(sqlite_db, chat_id=14, chat_kind="private", media_kind="photo",
                     status="done", recognition="failed", permanent=True,
                     error=None)          # триаж уже прошёл и стёр ошибку
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            _was, added, _rejected = await requeue.top_up(min_own=5, dry_run=False)
        assert added == 0

    @pytest.mark.asyncio
    async def test_failure_without_the_flag_gets_one_more_pass(self, sqlite_db, requeue):
        """События, деградировавшие ДО правки, поля не имеют — их берём ещё
        раз, и на этом проходе media-worker пометит их сам."""
        await _event(sqlite_db, chat_id=15, chat_kind="private", media_kind="photo",
                     status="done", recognition="failed")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            _was, added, _rejected = await requeue.top_up(min_own=5, dry_run=False)
        assert added == 1

    @pytest.mark.asyncio
    async def test_never_attempted_media_is_picked_up(self, sqlite_db, requeue):
        """Ровно затык 23.09.2026: очередь на нуле, доливка добирает 0, а
        1 665 подходящих медиа без единой попытки лежат месяцами. Запрос
        начинался с `media_recognition = 'failed'` и непробованных не видел."""
        await _event(sqlite_db, chat_id=40, chat_kind="private", media_kind="photo",
                     status="done")                      # метки попытки нет вовсе
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            _was, added, _rejected = await requeue.top_up(min_own=5, dry_run=False)
        assert added == 1
        assert (await _status(sqlite_db, "tg:40:photo:done:"))[0] == "media_pending"

    @pytest.mark.asyncio
    async def test_swept_media_is_not_pulled_back(self, sqlite_db, requeue):
        """Уборка метит выкинутое `media_skip_reason`, а не `media_recognition`.
        Без проверки причины доливка вернула бы его в очередь тем же проходом."""
        await _event(sqlite_db, chat_id=41, chat_kind="private", media_kind="photo",
                     status="done", skip_reason="kind")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            _was, added, _rejected = await requeue.top_up(min_own=5, dry_run=False)
        assert added == 0

    @pytest.mark.asyncio
    async def test_unrecognisable_kinds_do_not_fill_the_window(self, sqlite_db, requeue):
        """Стикеры и документы без метки не распознаём никогда — в окно LIMIT
        они не должны попадать, иначе вытеснят настоящую работу."""
        for kind in ("sticker", "document", "video"):
            await _event(sqlite_db, chat_id=42, chat_kind="private", media_kind=kind,
                         status="done", tag=kind)
        await _event(sqlite_db, chat_id=43, chat_kind="private", media_kind="photo",
                     status="done")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            mp.setattr(requeue, "TARGET", 1)      # need=1 → окно на 2 строки
            _was, added, rejected = await requeue.top_up(min_own=5, dry_run=False)
        assert (added, rejected) == (1, 0)
        assert (await _status(sqlite_db, "tg:43:photo:done:"))[0] == "media_pending"

    @pytest.mark.asyncio
    async def test_full_queue_is_left_alone(self, sqlite_db, requeue):
        for i in range(3):
            await _event(sqlite_db, chat_id=12, chat_kind="private",
                         media_kind="photo", status="media_pending", tag=str(i))
        await _event(sqlite_db, chat_id=13, chat_kind="private", media_kind="photo",
                     status="done", recognition="failed")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            mp.setattr(requeue, "TARGET", 2)
            was, added, _rejected = await requeue.top_up(min_own=5, dry_run=False)
        assert (was, added) == (3, 0)


class TestMeasure:
    """Настоящий остаток считает доливка, а не дашборд: политика «какие чаты
    вообще распознаём» живёт здесь. До 02.09 сайт показывал размер рабочего
    окна (442) и называл его очередью на триаж."""

    @pytest.mark.asyncio
    async def test_counts_only_what_policy_lets_through(self, sqlite_db, requeue):
        await _event(sqlite_db, chat_id=20, chat_kind="private", media_kind="photo",
                     status="done", recognition="failed", tag="a")
        await _event(sqlite_db, chat_id=20, chat_kind="private", media_kind="photo",
                     status="done", recognition="ok", tag="b")
        # канал политика не пропускает — ни в общий объём, ни в остаток
        await _event(sqlite_db, chat_id=21, chat_kind="channel", media_kind="photo",
                     status="done", recognition="failed")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            total, left = await requeue.measure(min_own=5, dry_run=True)
        assert (total, left) == (2, 1)

    @pytest.mark.asyncio
    async def test_never_recognised_counts_as_left(self, sqlite_db, requeue):
        await _event(sqlite_db, chat_id=22, chat_kind="private", media_kind="photo",
                     status="media_pending")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            total, left = await requeue.measure(min_own=5, dry_run=True)
        assert (total, left) == (1, 1)

    @pytest.mark.asyncio
    async def test_media_that_is_gone_is_not_left(self, sqlite_db, requeue):
        """До 23.09.2026 остаток включал медиа, которых нет в Telegram: из
        6 511 на дашборде 6 012 были такими, и цифра не опускалась ниже ~6 000
        при пустой очереди. Файла нет — это не долг, а потеря."""
        await _event(sqlite_db, chat_id=24, chat_kind="private", media_kind="photo",
                     status="done", recognition="failed", permanent=True, tag="gone")
        await _event(sqlite_db, chat_id=24, chat_kind="private", media_kind="photo",
                     status="done", recognition="failed", tag="retry")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            total, left = await requeue.measure(min_own=5, dry_run=True)
        assert (total, left) == (2, 1)

    @pytest.mark.asyncio
    async def test_writes_both_numbers_for_the_dashboard(self, sqlite_db, requeue):
        # set_control пишет raw-SQL с now() (Postgres) — даём SQLite аналог
        import vera_shared.db.engine as engine_mod
        from sqlalchemy import event
        from vera_shared.control import get_control

        @event.listens_for(engine_mod._engine.sync_engine, "connect")
        def _register_now(dbapi_conn, _rec):
            dbapi_conn.create_function(
                "now", 0, lambda: datetime.now(UTC).isoformat())

        await engine_mod._engine.dispose()   # пул создан до регистрации

        await _event(sqlite_db, chat_id=23, chat_kind="private", media_kind="photo",
                     status="done", recognition="failed")
        with pytest.MonkeyPatch.context() as mp:
            _wire(mp, requeue, sqlite_db)
            await requeue.measure(min_own=5, dry_run=False)
        assert await get_control(requeue.BACKLOG_TOTAL_KEY, "") == "1"
        assert await get_control(requeue.BACKLOG_LEFT_KEY, "") == "1"


@pytest.mark.asyncio
async def test_retag_rechecks_source_and_status_at_write(sqlite_db, requeue, monkeypatch):
    from sqlalchemy import select
    from vera_shared.db.models import EventRow

    _wire(monkeypatch, requeue, sqlite_db)
    cases = [("telegram", "done"), ("zalo", "done"), ("telegram", "pending")]
    for chat, (source, status) in enumerate(cases, 101):
        await _event(sqlite_db, source=source, chat_id=chat, media_kind="photo",
                     chat_kind="private", status=status)
    async with sqlite_db() as session:
        ids = list((await session.execute(select(EventRow.id))).scalars())
    assert await requeue._retag(ids, status="media_pending") == 1
    assert await requeue._retag(ids, status="media_pending") == 0
    assert await _status(sqlite_db, "tg:101:photo:done:") == ("media_pending", None)
    assert await _status(sqlite_db, "tg:102:photo:done:") == ("done", None)
    assert await _status(sqlite_db, "tg:103:photo:pending:") == ("pending", None)


@pytest.fixture
def steps(sqlite_db, monkeypatch):
    monkeypatch.setattr(media_requeue, "_steps", steps := AsyncMock())
    return steps


@pytest.mark.asyncio
async def test_worker_waits_the_whole_period_after_any_run(steps, monkeypatch):
    """Крон, ручной запуск и служба не складываются: иначе провалы шли бы на новый круг чаще."""
    now = _T0
    monkeypatch.setattr(media_requeue, "utc_naive_now", lambda: now)
    assert await media_requeue.run(only_if_due=True)          # проходов ещё не было
    assert not await media_requeue.run(only_if_due=True)
    now += media_requeue.EVERY / 2
    assert await media_requeue.run()                          # вручную или кроном, срок не смотрим
    now += media_requeue.EVERY - timedelta(minutes=1)
    assert not await media_requeue.run(only_if_due=True)
    now += timedelta(minutes=1)
    assert await media_requeue.run(only_if_due=True)
    assert steps.await_count == 3


@pytest.mark.asyncio
async def test_dry_or_failed_run_does_not_move_the_time(steps):
    assert await media_requeue.run(dry_run=True)
    steps.side_effect = RuntimeError("db")
    with pytest.raises(RuntimeError):
        await media_requeue.run(only_if_due=True)
    steps.side_effect = None
    assert await media_requeue.run(only_if_due=True)


@pytest.mark.asyncio
async def test_busy_lock_means_no_second_run(steps, monkeypatch):
    @asynccontextmanager
    async def busy(_key):
        yield False

    monkeypatch.setattr(media_requeue, "try_advisory_lock", busy)
    assert not await media_requeue.run()
    steps.assert_not_awaited()


@pytest.mark.asyncio
async def test_script_runs_the_same_function(steps, monkeypatch):
    spec = importlib.util.spec_from_file_location("media_requeue_script", _SCRIPT)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "init_engine", AsyncMock())
    await script.main(True)
    steps.assert_awaited_once_with(True)


@pytest.mark.asyncio
async def test_refill_keeps_the_broker_job_and_drops_the_old_lease(sqlite_db, requeue, monkeypatch):
    """Задание осталось от оборванной попытки: следующая заберёт его ответ, а не оплатит новое."""
    from sqlalchemy import select
    from vera_shared.db.models import EventRow

    _wire(monkeypatch, requeue, sqlite_db)
    await _event(sqlite_db, chat_id=50, chat_kind="private", media_kind="photo", status="done", recognition="failed")
    async with sqlite_db() as s:
        row = (await s.execute(select(EventRow))).scalar_one()
        row.metadata_ = {**row.metadata_, "media_job_id": 7, "media_submit_key": "key-1",
                         "media_retry_count": 2, "media_lease_id": "old"}
    assert (await requeue.top_up(min_own=5, dry_run=False))[1] == 1
    async with sqlite_db() as s:
        meta = (await s.execute(select(EventRow))).scalar_one().metadata_
    assert (meta["media_job_id"], meta["media_submit_key"]) == (7, "key-1")
    assert not {"media_retry_count", "media_lease_id"} & set(meta)
