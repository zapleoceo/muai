"""Опрос одного ящика (`poll_account`): доступ, прогон, курсор, статус и пауза.

Курсор в `gmail_accounts` двигается только после последней записанной
страницы. В журнал аккаунт попадает по id, не по адресу: адрес — персональные
данные.
"""
from __future__ import annotations

import logging
import os
from time import monotonic

import httpx
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.timeutil import utc_naive_now

from ingestor_gmail.gmail_api import ScopeInsufficient, TokenRevoked
from ingestor_gmail.gmail_store import mark_account_failed, mark_account_polled
from ingestor_gmail.mailbox import Mailbox, _access_token
from ingestor_gmail.mailbox_sync import Sync
from ingestor_gmail.quarantine import fault_reason

log = logging.getLogger("gmail")

POLL_S = max(5, int(os.environ.get("GMAIL_POLL_S", "10")))

_NO_SCOPE_ERROR = ("Нет доступа к Gmail (403): при входе не выдан "
                   "scope чтения писем. Переподключи с полным доступом.")


def _retry_delay(error: Exception, failures: int) -> int:
    delay = min(900, POLL_S * 2 ** min(failures, 7))
    if isinstance(error, httpx.HTTPStatusError):
        retry = error.response.headers.get("Retry-After", "")
        if retry.isdecimal():
            delay = max(delay, int(retry))
    return delay


async def poll_account(acc: GmailAccountRow, box: Mailbox | None = None) -> int:
    """One read-only mailbox sync. Advance only after the last committed page."""
    if acc.is_active is False or acc.needs_reauth:
        return 0
    box = box or Mailbox()
    if box.credential != acc.refresh_token_enc:
        box.credential = acc.refresh_token_enc
        box.access = box.cursor = ""
        box.retry_at = box.failures = box.reconcile_at = 0
    if monotonic() < box.retry_at:
        return 0
    sync = Sync(acc, "", letters=box.letters)
    started = utc_naive_now()
    try:
        for attempt in range(2):
            sync.token = await _access_token(acc, box)
            sync.postponed = ""
            sync.seen.clear()
            try:
                cursor = await sync.run(box)
                break
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 401:
                    raise
                box.access = ""
                if attempt:
                    raise
        await mark_account_polled(acc, started, cursor=cursor)
        if cursor is not None:
            box.cursor = ""
        if sync.postponed:
            await mark_account_failed(acc, sync.postponed, needs_reauth=False)
        box.failures = 0
    except (TokenRevoked, ScopeInsufficient) as error:
        box.access = ""
        reason = _NO_SCOPE_ERROR if isinstance(error, ScopeInsufficient) else "OAuth access revoked"
        await mark_account_failed(acc, reason, needs_reauth=True)
    except Exception as error:
        # Never log request URLs, headers, provider bodies or SQL parameters.
        reason = fault_reason(error)
        box.failures += 1
        box.retry_at = monotonic() + _retry_delay(error, box.failures)
        log.warning("Gmail account %s, retry scheduled (%s)", acc.id, reason)
        await mark_account_failed(acc, reason, needs_reauth=False)
    return sync.inserted
