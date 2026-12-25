"""Цена одного запроса ленты «Входящие»: ответ прежний, запросов не больше, счётчики без текста."""
import contextlib
import re
from datetime import timedelta

import pytest
import vera_shared.db.engine as engine_mod
from dashboard.console.inbox import feed, repo
from dashboard.console.inbox.policy import CHANNELS, SYSTEM
from inbox_feed_kit import (
    MAILBOX,
    page_view,
    previous_reads,
    tricky_day,
    waiting_for_owner,
)
from sqlalchemy import event as sa_event
from test_inbox_dispatch import add, event
from test_inbox_undecided import card, message
from vera_shared.db.models import ProjectMembershipRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Kv
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

# Так repo.events читает текст события; без текста там CASE … REGEXP.
TEXT = re.compile(r"substr\(events\.content_text, \?, \?\) AS content")
VARIANTS = ({}, {"decision": "undecided"}, {"decision": "history"}, {"decision": "pending"},
            {"decision": "work"}, {"decision": "action"}, {"decision": "open"}, {"q": "Повтор"},
            {"project": "Vera"}, {"project": "-"}, {"area": "personal"}, {"area": "work"},
            {"cards": False}, {"oldest": True})


def _text(n, body, **kw):
    row = event(n, **kw)
    row.content_text = body
    return row


def _update(ident, key, at, reason):
    return Kv(kind="office_tg_update", id=ident,
              body={"room": "main", "task_id": key, "at": at.isoformat(), "reason": reason})


async def _seed(db):
    now = utc_naive_now()
    await add(db, *message(1), *message(2, task="vera-inbox-2"), *message(3, status="closed"),
              *message(4, None, status="deciding", decision="pending"), *message(5, "no_action"),
              *message(7, project="itstep"), *message(9),
              _text(20, "Отчёт IT STEP за неделю"), _text(21, "Задача SIN-42 готова"),
              _text(22, "наitstep без границы слова"), event(23, meta={"chat_id": "-1000000000022"}),
              ProjectMembershipRow(project="itstep", kind="chat", key="22", source="test"),
              event(24, meta={"direction": "sent"}), event(25, status="hidden"),
              _text(26, "Повтор"), _text(27, "Повтор"),
              event(30, at=now - timedelta(days=1) + timedelta(minutes=10)),
              event(31, at=now - timedelta(days=1, minutes=10)),
              card("vera-inbox-2", "2"), card("development", "9"))
    at = utc_naive_now()
    # Два уточнения одной карточки (побеждает позднее) и старое — к карточке, которой нет.
    await add(db, _update("u1", "development", at + timedelta(seconds=1), "Первое уточнение"),
              _update("u2", "development", at + timedelta(seconds=2), "Второе уточнение"),
              _update("u3", "gone", at - timedelta(days=30), "Старое уточнение"))


async def _page(**kw):
    return await feed.inbox(kw.pop("source", ""), kw.pop("decision", ""), kw.pop("q", ""),
                            kw.pop("before", ""), **kw)


@contextlib.contextmanager
def _statements():
    seen = []

    def record(conn, cursor, statement, *args):
        seen.append(statement)

    engine = engine_mod._engine.sync_engine
    sa_event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        sa_event.remove(engine, "before_cursor_execute", record)


async def test_answer_matchesprevious_reads(sqlite_db, monkeypatch):
    await _seed(sqlite_db)
    for variant in VARIANTS:
        after = page_view(await _page(**variant))
        with previous_reads(monkeypatch):
            before = page_view(await _page(**variant))
        assert after == before, variant
    page = await _page()
    decisions = {m["id"]: m["decision"] for m in page["items"]}
    assert decisions["20"] == decisions["21"] == decisions["23"] == "work"
    assert decisions["22"] != "work"
    assert not {"24", "25"} & set(decisions) and "31" in decisions
    office = {m["task"]["task_id"]: m for m in page["items"] if m["source"] == "office"}
    assert office["development"]["reason"] == "Второе уточнение"


async def test_day_groups_count_like_single_events(sqlite_db, monkeypatch):
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", MAILBOX)
    day = tricky_day(1000)
    await add(sqlite_db, *day, ProjectMembershipRow(project="itstep", kind="chat", key="22", source="test"))
    for variant in ({}, {"project": "veranda"}, {"project": "personal"}, {"area": "work"}, {"area": "personal"}):
        after = page_view(await _page(**variant))
        with previous_reads(monkeypatch):
            before = page_view(await _page(**variant))
        assert after == before, variant
    groups = await repo.day_groups(utc_naive_now() - timedelta(days=1), CHANNELS + SYSTEM)
    assert sum(group["n"] for group in groups) == sum(row.triage_status != "hidden" for row in day)
    await add(sqlite_db, *waiting_for_owner(day))
    for variant in ({}, {"decision": "undecided"}):
        after = page_view(await _page(**variant))
        with previous_reads(monkeypatch):
            assert after == page_view(await _page(**variant)), variant
    assert after["counts"]["undecided"] > 30


async def test_same_kind_of_events_is_one_group(sqlite_db):
    now = utc_naive_now()
    await add(sqlite_db, *(_text(n, f"Сообщение {n}", at=now - timedelta(minutes=n)) for n in range(1, 60)))
    group, = await repo.day_groups(now - timedelta(days=1), CHANNELS)
    assert (group["n"], group["at"]) == (59, now - timedelta(minutes=1))
    assert "content" not in group


async def test_queries_do_not_grow_with_the_day(sqlite_db, monkeypatch):
    # Страница — 30 свежих строк: события старше карточки, поэтому карточка на ней видна.
    hour = utc_naive_now() - timedelta(hours=1)
    await add(sqlite_db, *(event(n, at=hour) for n in range(1, 41)), *message(50, at=hour), card("development", "9"))
    scans = []
    scan = repo._scan_refs

    async def counted():
        scans.append(1)
        return await scan()

    monkeypatch.setattr(repo, "_scan_refs", counted)
    await feed.inbox("", "", "", "")  # прогрев кэшей процесса
    scans.clear()
    with _statements() as small:
        await feed.inbox("", "", "", "")
    assert len(scans) == 1
    now = utc_naive_now()
    await add(sqlite_db, *(event(n, at=now - timedelta(hours=12)) for n in range(100, 400)),
              *(_update(f"u{n}", "development", now + timedelta(milliseconds=n), f"Уточнение {n}")
                for n in range(50)))
    scans.clear()
    with _statements() as large:
        page = await feed.inbox("", "", "", "")
    assert len(scans) == 1
    assert len(large) == len(small)
    assert next(m for m in page["items"] if m["source"] == "office")["reason"] == "Уточнение 49"


async def test_counters_and_undecided_do_not_read_text(sqlite_db):
    await add(sqlite_db, _text(1, "Отчёт IT STEP"), *message(2), event(3))
    rows = await repo.events(since=utc_naive_now() - timedelta(days=1), text=False)
    assert {r["id"]: r["content"] for r in rows} == {1: "Отчёт IT STEP", 2: None, 3: None}
    with _statements() as seen:
        page = await feed.inbox("", "", "", "")
    readers = [s for s in seen if TEXT.search(s)]
    # Построчно текст читает только выборка страницы; счётчики суток и «Ждут решения» — без него.
    assert readers and all("LIMIT" in s for s in readers)
    assert page["counts"]["work"] == 1 and page["counts"]["undecided"] == 1
