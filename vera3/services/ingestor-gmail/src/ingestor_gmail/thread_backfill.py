"""Дозаполнение thread_id / message_id / in_reply_to у сохранённых писем Gmail.

Без тела письма (format=metadata, 5 единиц квоты против 60), по одному ящику за раз
с паузой между запросами. Повторный прогон берёт только письма без thread_id.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from time import monotonic

import httpx
from vera_shared.backfill_lock import exclusive_backfill
from vera_shared.ingest.gmail_ids import message_id
from vera_shared.ingest.gmail_thread import HEADERS, thread_fields

from ingestor_gmail.gmail_api import fetch_headers
from ingestor_gmail.reingest_run import MessageFetcher
from ingestor_gmail.thread_store import accounts_missing, apply_fields, load_missing

log = logging.getLogger("gmail-thread-backfill")
#: 20 запросов/с × 5 единиц = 100 единиц/с на ящик при потолке Gmail 250.
INTERVAL = 0.05
PAGE = 200


@dataclass
class Report:
    apply: bool
    selected: int = 0
    found: int = 0
    not_found: int = 0
    no_token: int = 0
    applied: int = 0
    per_account: dict[str, int] = field(default_factory=dict)


async def _fields_for(client: httpx.AsyncClient, token: str, account: str,
                      key: str) -> dict[str, str] | None:
    mid = message_id(account, key)
    if not mid:
        return None
    msg = await fetch_headers(client, token, mid, HEADERS)
    return thread_fields(msg) if msg else None


async def _account(account: str, token: str, report: Report, limit: int | None) -> None:
    after, done = 0, 0
    async with httpx.AsyncClient(timeout=30) as client:
        while limit is None or done < limit:
            page = await load_missing(account, after, PAGE if limit is None else min(PAGE, limit - done))
            if not page:
                return
            updates: list[tuple[int, dict[str, str]]] = []
            for ev in page:
                started = monotonic()
                fields = await _fields_for(client, token, account, ev.source_event_id)
                if fields and "thread_id" in fields:
                    updates.append((ev.id, fields))
                else:
                    report.not_found += 1
                await asyncio.sleep(max(0.0, INTERVAL - (monotonic() - started)))
            report.selected += len(page)
            report.found += len(updates)
            report.per_account[account] = report.per_account.get(account, 0) + len(updates)
            if report.apply:
                report.applied += await apply_fields(updates)
            after, done = page[-1].id, done + len(page)
            log.info("%s: обработано %d", account, done)


async def run(apply: bool, account: str | None = None, limit: int | None = None,
              fetcher: MessageFetcher | None = None) -> Report:
    report, fetcher = Report(apply=apply), fetcher or MessageFetcher()
    async with exclusive_backfill():  # не вместе с вложениями и денежными фактами V2
        for acc in sorted(await accounts_missing()):
            if account and acc != account:
                continue
            token = await fetcher.token(acc)
            if token is None:
                report.no_token += 1
                continue
            await _account(acc, token, report, limit)
    return report
