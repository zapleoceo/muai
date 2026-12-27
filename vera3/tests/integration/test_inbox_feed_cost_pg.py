# ruff: noqa: E402
"""PostgreSQL: лента «Входящие» за сутки из 20 тысяч событий — тот же ответ и цена чтения до и после.

Замер виден в сводке предупреждений pytest одной строкой FEED.
"""
from __future__ import annotations

import os
import time
import warnings

import pytest
import pytest_asyncio

# Пульт читает их при импорте; значения те же, что в tests/unit/conftest.py.
for name, value in {"TOKEN_SECRET": "0" * 44, "TELEGRAM_BOT_TOKEN": "1:test", "OWNER_TELEGRAM_ID": "169510539"}.items():
    os.environ.setdefault(name, value)
from dashboard.console.inbox import feed
from inbox_feed_kit import (
    MAILBOX,
    assert_day_without_text,
    page_view,
    previous_reads,
    reads,
    tricky_day,
    waiting_for_owner,
)
from sqlalchemy import text
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models import ProjectMembershipRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import receipt_store as store
from vera_shared.inbox.read_policy import CHANNELS, SYSTEM, visible, work
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
EVENTS, CARDS, UPDATES = 20_000, 1_100, 2_000
# Размеры как на проде: текст около 700 знаков, служебные поля по полкилобайта, 200 чатов, 500 авторов.
SEED = """
INSERT INTO events (id, source, source_event_id, account, category, project, content_text, entity_hints, metadata,
                    triage_metadata, occurred_at, received_at, triage_status, importance)
SELECT n, CASE WHEN n % 5 = 0 THEN 'gmail' ELSE 'telegram' END, 'seed-' || n, 'box' || n % 3, 'generic', 'personal',
       repeat(md5(n::text) || ' обычное сообщение без поручений. ', 1 + n % 20), '[]',
       jsonb_build_object('chat_id', (n % 200)::text, 'chat_title', 'Чат ' || n % 200, 'sender_id', n % 500,
                          'subject', 'Тема ' || n, 'from', 'user' || n || '@example.org', 'pad', repeat(md5(n::text), 12)),
       jsonb_build_object('needs_action', n % 7 = 0, 'topics', '["дом"]'::jsonb, 'pad', repeat(md5(n::text), 10)),
       CAST(:now AS timestamp) - n * interval '4 seconds', CAST(:now AS timestamp), 'done', n % 100
FROM generate_series(1, CAST(:rows AS int)) AS n"""
CARD_SEED = """
INSERT INTO room_tasks (room, task_id, title, created_by, status, project, refs, created_at, updated_at,
                        fencing_token, paths, priority, depends_on, auto_pickup)
SELECT 'main', 'dev-' || n, 'Карточка ' || n, 'agent', CASE WHEN n <= 45 THEN 'open' ELSE 'done' END, 'personal',
       jsonb_build_array(jsonb_build_object('kind', 'event', 'ref', n::text)),
       CAST(:now AS timestamp) - n * interval '1 minute', CAST(:now AS timestamp) - n * interval '1 minute',
       0, '[]', 2, '[]', false
FROM generate_series(1, CAST(:rows AS int)) AS n"""
UPDATE_SEED = """
INSERT INTO console_studio_items (kind, id, body)
SELECT 'office_tg_update', n::text, jsonb_build_object('room', 'main', 'task_id', 'dev-' || n % 1100,
       'at', to_char(CAST(:now AS timestamp) - n * interval '1 hour', 'YYYY-MM-DD"T"HH24:MI:SS'), 'reason', 'Уточнение ' || n)
FROM generate_series(1, CAST(:rows AS int)) AS n"""


@pytest_asyncio.fixture
async def base(pg_schema_reset, monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    monkeypatch.setenv("OFFICE_ROOM", "main")
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", MAILBOX)
    monkeypatch.delenv("INBOX_STORE", raising=False)
    assert store.mode() == "tables"
    await close_engine()
    engine = await init_engine(url)
    async with engine.begin() as db:
        await pg_schema_reset(db)
    yield
    await close_engine()


async def _answers_match(monkeypatch, *variants: dict) -> None:
    for variant in variants:
        async def page(decision: str = "", **scope: str) -> dict:
            return page_view(await feed.inbox("", decision, "", "", **scope))

        after = await page(**variant)
        with previous_reads(monkeypatch):
            before = await page(**variant)
        assert after == before, variant


async def test_day_without_text_gives_the_same_answer(base, monkeypatch):
    day = tricky_day(1000)
    ids = [row.id for row in day]
    async with get_session() as db:
        db.add_all([*day, ProjectMembershipRow(project="itstep", kind="chat", key="22", source="test")])
    await _answers_match(monkeypatch, {}, {"project": "veranda"}, {"area": "work"}, {"area": "personal"})
    sources = CHANNELS + SYSTEM
    # База отсеивает, решает work(): на каждой строке он обязан ответить так же, как по полному тексту.
    full, short = [{row["id"]: (visible(row), work(row, {"22"})) for row in await repo.events(ids=ids, sources=sources, text=text)}
                   for text in (True, False)]
    assert short == full and {decided for _, decided in full.values()} == {True, False}
    async with get_session() as db:
        db.add_all(waiting_for_owner(day))
    await _answers_match(monkeypatch, {}, {"decision": "undecided"})


async def _took() -> float:
    started = time.perf_counter()
    await feed.inbox("", "", "", "")
    return (time.perf_counter() - started) * 1000


async def test_twenty_thousand_events(base, monkeypatch):
    now = utc_naive_now()
    async with get_session() as db:
        for statement, rows in ((SEED, EVENTS), (CARD_SEED, CARDS), (UPDATE_SEED, UPDATES)):
            await db.execute(text(statement), {"now": now, "rows": rows})
    async with get_session() as db:
        for table in ("events", "room_tasks", "console_studio_items", "inbox_items"):
            await db.execute(text(f"ANALYZE {table}"))
    await _answers_match(monkeypatch, {}, {"decision": "open"})

    with reads() as after:
        await feed.inbox("", "", "", "")
    with previous_reads(monkeypatch), reads() as before:
        await feed.inbox("", "", "", "")
    # Время только для сводки: на общей машине оно пляшет сильнее самой разницы. Замеры чередуются.
    spent: dict[str, list[float]] = {"before": [], "after": []}
    for _ in range(5):
        spent["after"].append(await _took())
        with previous_reads(monkeypatch):
            spent["before"].append(await _took())
    warnings.warn(f"FEED page: before {min(spent['before']):.0f} ms ({before}), "
                  f"after {min(spent['after']):.0f} ms ({after})", stacklevel=1)
    assert_day_without_text(after, before, EVENTS)
