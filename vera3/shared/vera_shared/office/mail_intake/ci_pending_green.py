"""A recent CI letter may have arrived just as its run was restarted.

Only the same run and attempt, verified green, can turn its pending journal item into
a harmless handled result. Orphan branch failures also recheck their exact source and green
rerun through the intake's historic routing. Never contact Gmail or widen the mail scope here.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import httpx
from sqlalchemy import String, and_, cast, func, or_, select

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Receipt
from vera_shared.db.models_office_mail import OfficeMailItemRow as Signal
from vera_shared.inbox import event_repo
from vera_shared.inbox.runtime_rapid.mark_read_timing import WINDOW
from vera_shared.ingest import gmail_mark_read
from vera_shared.ingest.gmail_ids import event_key
from vera_shared.office.mail_intake import ci_decision, ci_github, ci_mark_proof, ci_rules, trust
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
INTERVAL = timedelta(minutes=5)
CANDIDATES, CHECKED = 500, 5
_last: dict[str, datetime] = {}


async def _keys(now: datetime) -> list[tuple[str, str]]:
    accounts = trust.personal_accounts()
    scope = gmail_mark_read.exact_scope()
    if not accounts or scope is not None and not scope:
        return []
    exact = (or_(*(and_(func.lower(Event.account) == account,
                         Event.source_event_id.in_((mid, event_key(account, mid))))
                   for account, mid in scope)) if scope is not None else True)
    since = now - WINDOW
    async with get_session() as s:
        found = (await s.execute(
            select(Signal.key, Signal.reason, Signal.created_at)
            .join(Receipt, (Receipt.kind == event_repo.RECEIPT)
                  & (Receipt.body["ci_key"].as_string() == Signal.key))
            .join(Event, Receipt.id == cast(Event.id, String))
            .where(Signal.kind == "ci", Signal.decision == "ignored",
                   Signal.reason.in_(("pending", "branch_without_card")),
                   Signal.created_at >= since, Signal.created_at <= now - INTERVAL,
                   Event.source == "gmail", Event.received_at >= since,
                   Event.occurred_at >= since, Event.triage_status == "done",
                   func.lower(Event.account).in_(accounts), exact)
            .distinct().order_by(Signal.created_at, Signal.key).limit(CANDIDATES))).all()
    return [(key, reason) for key, reason, _ in found]


async def recheck(http: httpx.AsyncClient, *,
                  branch_recheck: Callable[[httpx.AsyncClient, str], Awaitable[None]] | None = None) -> None:
    """At most five normal live checks per pass, each no more often than five minutes."""
    if gmail_mark_read.mode() == "off":
        return
    now = utc_naive_now()
    for key, at in list(_last.items()):
        if at < now - WINDOW:
            del _last[key]
    checked = 0
    allowed = trust.office_repos()
    for key, reason in await _keys(now):
        parts = ci_rules.parse_key(key)
        if not parts or parts[0] not in allowed:
            continue
        repo, run_id, attempt, sha = parts
        if key in _last and now - _last[key] < INTERVAL:
            continue
        checked += 1
        _last[key] = now
        try:
            if reason == "branch_without_card":
                if branch_recheck is not None:
                    await branch_recheck(http, key)
                if checked >= CHECKED:
                    break
                continue
            run = await ci_github.fetch_run(http, repo, run_id)
            proof = (ci_mark_proof.for_run(run, run, ci_rules.SUCCEEDED)
                     if run.run_attempt == attempt and (sha is None or run.head_sha == sha) else None)
            if proof and repo in trust.office_repos():
                async with get_session() as s:
                    item = await s.get(Signal, key, with_for_update=True, populate_existing=True)
                    if (item and item.kind == "ci" and item.decision == "ignored"
                            and item.reason == "pending" and not item.task_ids):
                        item.reason = ci_rules.SUCCEEDED
                        item.data = {ci_decision.FACTS: ci_decision.evidence(run, run.pr_numbers, ()), **proof}
        except ci_github.GithubRateLimited:
            log.warning("office mail CI pending check: GitHub rate limited")
            return
        except ci_github.GithubUnavailable:
            pass  # no verified result; the journal remains unchanged
        if checked >= CHECKED:
            break
