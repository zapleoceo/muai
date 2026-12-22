"""Дозаполнение текста вложений и денежных фактов у писем Gmail за N месяцев.

Письма с вложениями находим поиском Gmail `has:attachment newer_than:…` (дёшево:
только id), дальше по одному читаем полное письмо (60 единиц квоты, пауза
FULL_INTERVAL) и дописываем текст вложений. Метка `metadata.attachments_done`
ставится вместе с текстом, поэтому повторный прогон пропускает сделанное и
продолжает с недоделанного. Под общим локом дозаполнителей (`backfill_lock`).
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field

import httpx
from sqlalchemy import text
from vera_shared.db.engine import get_session
from vera_shared.ingest.gmail_ids import event_key
from vera_shared.money.fact_store import save_facts
from vera_shared.money.facts import extract_facts
from vera_shared.money.finance_scope import finance_scope
from vera_shared.projects.source_identity import veranda_mail_pattern, veranda_mail_sql

from ingestor_gmail.attachments import attachment_blocks
from ingestor_gmail.gmail_api import FULL_INTERVAL, fetch_full_messages, list_pages
from ingestor_gmail.reingest_run import MessageFetcher

log = logging.getLogger("gmail-attachment-backfill")

_SELECT = text("SELECT id, source_event_id, occurred_at FROM events WHERE source = 'gmail' "
               "AND account = :acc AND source_event_id = ANY(:keys) "
               "AND project = 'personal' AND triage_status <> 'hidden' "
               f"AND NOT ({veranda_mail_sql('events')}) AND NOT (metadata ? 'attachments_done')")
#: WHERE повторяет условие выбора: второй прогон или живой приёмник не удвоят текст.
_APPLY = text("UPDATE events SET content_text = content_text || :blocks, "
              "metadata = CAST(:meta AS jsonb) || metadata "
              "WHERE id = :id AND source = 'gmail' AND project = 'personal' "
              "AND triage_status <> 'hidden' AND NOT (metadata ? 'attachments_done') "
              f"AND NOT ({veranda_mail_sql('events')}) RETURNING content_text")


@dataclass
class Report:
    apply: bool
    listed: int = 0
    pending: int = 0
    with_text: int = 0
    applied: int = 0
    facts_added: int = 0
    no_token: int = 0
    per_account: dict[str, int] = field(default_factory=dict)


async def _pending(acc: str, ids: list[str]) -> dict[str, tuple[int, object]]:
    by_key = {event_key(acc, m): m for m in ids} | {m: m for m in ids}
    async with get_session() as s:
        rows = (await s.execute(_SELECT, {"acc": acc, "keys": list(by_key),
                                         "veranda_mail_pattern": veranda_mail_pattern()})).all()
    return {by_key[r[1]]: (r[0], r[2]) for r in rows}


async def _one(client: httpx.AsyncClient, token: str, mid: str, event_id: int,
               occurred_at, report: Report) -> None:
    messages = await fetch_full_messages(token, [mid])
    blocks, names = await attachment_blocks(client, token, messages[0]) if messages else ("", [])
    if blocks:
        report.with_text += 1
    if not report.apply:
        return
    meta = {"attachments_done": True, **({"attachment_names": names} if names else {})}
    async with get_session() as s:
        res = await s.execute(_APPLY, {"id": event_id, "blocks": blocks, "meta": json.dumps(meta),
                                      "veranda_mail_pattern": veranda_mail_pattern()})
        row = res.first()
        if row is not None:
            report.applied += 1
            if blocks:
                report.facts_added += await save_facts(s, event_id, occurred_at,
                                                       extract_facts(row[0]))
        await s.commit()


async def run(apply: bool, account: str | None = None, months: int = 12,
              limit: int | None = None, fetcher: MessageFetcher | None = None,
              accounts: list[str] | None = None) -> Report:
    report, fetcher = Report(apply=apply), fetcher or MessageFetcher()
    if accounts is None:  # личные ящики по правилу Финансов
        accounts = [a for src, a in finance_scope() if src == "gmail"]
    for acc in sorted(accounts):
        if account and acc != account:
            continue
        token = await fetcher.token(acc)
        if token is None:
            report.no_token += 1
            continue
        done = 0
        async with httpx.AsyncClient(timeout=30) as client:
            async for ids in list_pages(token, f"has:attachment newer_than:{30 * months}d"):
                report.listed += len(ids)
                todo = await _pending(acc, ids)
                report.pending += len(todo)
                for mid, (event_id, occurred_at) in todo.items():
                    if limit is not None and done >= limit:
                        break
                    await _one(client, token, mid, event_id, occurred_at, report)
                    done += 1
                    await asyncio.sleep(FULL_INTERVAL)
                if limit is not None and done >= limit:
                    break
        report.per_account[acc] = done
        log.info("%s: обработано %d писем с вложениями", acc, done)
    return report
