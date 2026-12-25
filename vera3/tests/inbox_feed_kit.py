"""Прежнее чтение ленты «Входящие» и события суток для сверки с новым: SQLite и Postgres."""
from __future__ import annotations

import contextlib
from datetime import timedelta

from dashboard.console.inbox import repo
from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.projects.rules import OWNER_TG_ID
from vera_shared.timeutil import utc_naive_now

MAILBOX = "shop@example.org"


@contextlib.contextmanager
def previous_reads(monkeypatch):
    """Прежний способ: сутки построчно и с текстом, разбор ссылок на каждую проверку, все уточнения."""
    events, decisions = repo.events, repo.direct_decisions

    async def full_events(**kw):
        kw.pop("text", None)
        return await events(**kw)

    async def whole_day(since, sources):
        return [{**row, "n": 1} for row in await events(since=since, sources=sources)]

    async def all_decisions(since=None):
        return await decisions()

    with monkeypatch.context() as patch:
        patch.setattr(repo, "events", full_events)
        patch.setattr(repo, "day_groups", whole_day)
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
