"""Прежнее чтение ленты «Входящие» и события суток для сверки с новым: SQLite и Postgres."""
from __future__ import annotations

import contextlib
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import event
from vera_shared.db import engine as engine_mod
from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox import event_repo as repo
from vera_shared.projects.rules import OWNER_TG_ID
from vera_shared.timeutil import utc_naive_now

MAILBOX = "shop@example.org"


@dataclass
class Answer:
    """Что база вернула на один запрос: сколько строк и сколько знаков в каждом непустом столбце."""
    rows: int
    chars: Counter[str]


@dataclass
class Reads:
    answers: list[Answer] = field(default_factory=list)

    @property
    def rows(self) -> int:
        return sum(answer.rows for answer in self.answers)

    @property
    def chars(self) -> int:
        return sum(answer.chars.total() for answer in self.answers)

    def day(self) -> Answer:
        """Самый большой ответ — события суток."""
        return max(self.answers, key=lambda answer: answer.rows)

    def __str__(self) -> str:
        return f"{len(self.answers)} queries, {self.rows} rows, {self.chars} chars"


@contextlib.contextmanager
def reads() -> Iterator[Reads]:
    """Всё, что за это время пришло из базы. От скорости машины не зависит."""
    found = Reads()

    def record(conn, cursor, *args) -> None:
        if not cursor.description:
            return
        names, answer = [column[0] for column in cursor.description], Answer(len(cursor._rows), Counter())
        for row in cursor._rows:
            for name, value in zip(names, row, strict=True):
                if value is not None:
                    answer.chars[name] += len(str(value))
        found.answers.append(answer)

    engine = engine_mod._engine.sync_engine
    event.listen(engine, "after_cursor_execute", record)
    try:
        yield found
    finally:
        event.remove(engine, "after_cursor_execute", record)


def assert_day_without_text(after: Reads, before: Reads, events: int) -> None:
    """Правка делалась ради этого: сутки читаются построчно, но без текста, и ничего не читается сверх прежнего."""
    day, full = after.day(), before.day()
    assert day.rows == full.rows == events, f"сутки: {day.rows} и {full.rows} строк вместо {events}"
    assert full.chars["content"] > events, "прежнее чтение обязано брать текст"
    assert "content" not in day.chars, f"вернулось чтение текста за сутки: {day.chars['content']} знаков"
    assert set(day.chars) == set(full.chars) - {"content"}, f"столбцы суток: {set(day.chars) ^ set(full.chars)}"
    # Текст остаётся только у страницы: он не растёт вместе с сутками.
    page = sum(answer.chars["content"] for answer in after.answers)
    shown = sum(answer.chars["content"] for answer in before.answers) - full.chars["content"]
    assert 0 < page <= shown, f"текст страницы: {page} знаков, прежде {shown}"
    assert len(after.answers) <= len(before.answers) and after.rows <= before.rows and after.chars < before.chars, (
        f"прочитано {after}, прежде {before}")


@contextlib.contextmanager
def previous_reads(monkeypatch):
    """Прежний способ: сутки построчно и с текстом, разбор ссылок на каждую проверку, все уточнения."""
    events, decisions = repo.events, repo.direct_decisions

    async def full_events(**kw):
        kw.pop("text", None)
        return await events(**kw)

    async def all_decisions(since=None):
        return await decisions()

    with monkeypatch.context() as patch:
        patch.setattr(repo, "events", full_events)
        patch.setattr(repo, "direct_decisions", all_decisions)
        patch.setattr(repo, "shared_refs", contextlib.nullcontext)
        yield


def tricky_day(first: int) -> list[EventRow]:
    """По событию на каждое поле, от которого зависят видимость, IT STEP, Веранда и решение."""
    signal = {"summary": "Ответить"}
    cases = [
        *({"text": text} for text in ("Отчёт IT STEP", "Задача SIN-42", "наitstep слитно", "basin-1 рядом", "it\nstep",
                                     "SiNtOs", "ſintos", "SİNOS", "ıt step", "яsinos", "sinosя", "(sinos)", "_sinos", "sin-٣", "sin-x",
                                     # policy.work видит первые 4000 знаков: метка целиком, разрезана, граница слова на разрезе
                                     "я" * 3992 + " IT STEP", "я" * 3994 + " IT STEP", "я" * 3994 + " sintosя")),
        *({"source": "gmail", "meta": {key: value}} for key in ("subject", "from", "to", "window_title", "project_dir")
          for value in ("Курс IT STEP", "обычное")),
        {"source": "gmail", "meta": {"to": ["a@example.org", "it-step@example.org"]}},
        *({"source": "gmail", "meta": {key: f"Магазин <{MAILBOX.upper()}>"}} for key in ("to", "from", "cc", "delivered_to")),
        {"source": "gmail", "meta": {"subject": MAILBOX}}, {"source": "gmail", "account": MAILBOX},
        {"source": "gmail", "account": "other@itstep.org"},
        *({"meta": {"direction": value}} for value in ("sent", "outgoing", "received")),
        *({"meta": {"from_me": value}} for value in (True, False, "", 1)), {"meta": {"author_role": "self"}},
        *({"meta": {"sender_id": value}} for value in (OWNER_TG_ID, str(OWNER_TG_ID), f"9{OWNER_TG_ID}", 5)),
        {"meta": {"sender_username": "@LeoMatchBot"}}, {"meta": {"chat_username": "leomatchbot"}},
        {"meta": {"chat_title": "Дайвинчик 2"}}, {"meta": {"chat_title": "Sinhrm"}},
        {"source": "whatsapp", "meta": {"chat_title": "Sinhrm"}}, {"source": "whatsapp", "meta": {"history": True}},
        {"source": "zalo", "meta": {"history": "да"}}, {"source": "whatsapp", "meta": {"history": False}},
        {"meta": {"chat_id": "-1000000000022"}}, {"meta": {"chat_id": -1000000000022}}, {"meta": {"chat_id": "имя"}},
        {"source": "slack", "meta": {"channel_name": "alerts"}}, {"source": "slack", "meta": {"channel_kind": "im"}},
        *({"source": "vera_chat", "meta": meta} for meta in ({"role": "user"}, {"role": "assistant"},
                                                             {"role": "user", "private": False})),
        {"triage": {"signals": [{"summary": "Сдать SIN-7"}]}}, {"triage": {"signals": ["SIN-7"]}},
        *({"importance": 0, "triage": {"signals": value}} for value in ([signal], [], ["строка"], None)),
        *({"triage": {"needs_action": value}} for value in (True, False, "true", 1)),
        *({"status": value} for value in ("pending", "error", "archived", "hidden")),
        {"project": "news"}, {"project": None}, {"project": "itstep"}, {"project": "veranda"},
        {"source": "deploy"}, {"source": "claude", "meta": None}, {"source": "instagram", "triage": None},
    ]
    now = utc_naive_now()
    rows = []
    for n, case in enumerate(cases, first):
        rows.append(EventRow(
            id=n, source=case.get("source", "telegram"), source_event_id=str(n), account=case.get("account"),
            project=case.get("project", "personal"), content_text=case.get("text", "Обычное сообщение"),
            occurred_at=now - timedelta(minutes=n - first + 1), metadata_=case.get("meta", {}),
            triage_status=case.get("status", "done"), importance=case.get("importance", 50),
            triage_metadata=case.get("triage", {"topics": []})))
    return rows


def waiting_for_owner(rows: list[EventRow]) -> list[InboxItemRow]:
    """Каждое событие ждёт решения: отбор «Ждут решения» проверяет все."""
    return [InboxItemRow(source_kind="event", source_ref=str(row.id), status="decided", steps=[],
                         kv_receipt={"decision": "memory", "reason": "Проверка", "dispatcher_reaction": "needs_owner"})
            for row in rows]


def page_view(page: dict) -> dict:
    tiles = sorted((s["id"], s.get("count_24h"), s.get("last_at")) for s in page["sources"])
    return {**{key: value for key, value in page.items() if key != "sources"}, "sources": tiles}
