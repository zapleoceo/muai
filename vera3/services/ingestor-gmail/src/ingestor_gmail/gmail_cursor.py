"""Окно листинга Gmail (`build_query`) и дедуп по БД (`filter_new_ids`).

Чистые решения курсора без сети и без состояния ящика. Курсор сохраняет
`gmail_store.mark_account_polled` из `mailbox_poll.poll_account`.
"""
from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

from ingestor_gmail.gmail_store import load_known_message_ids

CURSOR_OVERLAP = timedelta(hours=int(os.environ.get("GMAIL_CURSOR_OVERLAP_H", "24")))


async def filter_new_ids(all_ids: list[str], per_run: int, account: str | None = None) -> tuple[list[str], bool]:
    """Отсечь уже забранные id по БД. truncated=True — новых больше per_run,
    курсор last_polled_at в этот прогон двигать нельзя (хвост доберём потом)."""
    if not all_ids:
        return [], False
    known = await load_known_message_ids(all_ids, account)
    new_ids = [i for i in dict.fromkeys(all_ids) if i not in known]
    return new_ids, len(new_ids) > per_run


def build_query(last_polled_at: datetime | None) -> str:
    """Поисковый запрос листинга.

    `after:YYYY/MM/DD` — календарные сутки, и Gmail считает их не в UTC, в
    котором хранится last_polled_at: письмо, пришедшее между UTC-полуночью и
    полуночью по Gmail, после опроса в первые часы UTC-суток выпадало из
    `after:` навсегда. Unix-время в секундах точное; отступ в CURSOR_OVERLAP
    покрывает письма, проиндексированные с опозданием (дубли отсекает
    filter_new_ids по БД).
    """
    if last_polled_at is None:
        return "newer_than:7d"
    since = last_polled_at.replace(tzinfo=UTC) - CURSOR_OVERLAP
    return f"after:{int(since.timestamp())}"
