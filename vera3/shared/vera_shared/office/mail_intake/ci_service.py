"""Проход приёма: письма после курсора → сверка с GitHub → событие карточки или новая карточка.

Включается `OFFICE_MAIL_INTAKE=on`. Первый проход только ставит курсор на последнее письмо:
старую почту не разбираем. Сверка с GitHub идёт до транзакции; запись сигнала, события,
побудки и сдвиг курсора — одной транзакцией на письмо, поэтому сбой не теряет и не
удваивает письмо. GitHub недоступен — проход останавливается, курсор стоит.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.office.mail_intake import ci_github, ci_rules
from vera_shared.office.mail_intake import repository as repo
from vera_shared.office.mail_intake.ci_github import GithubUnavailable, RunFacts
from vera_shared.office.mail_intake.ci_mail import CiMail, parse_ci_mail
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
CONSUMER = "office-mail-ci"
BATCH = 20
MAX_CARDS = 5
NEXT_ACTION = "Разобрать падение CI по ссылке на прогон и починить."


@dataclass(frozen=True)
class Mail:
    event_id: int
    source_key: str
    metadata: dict[str, Any] | None
    text: str


@dataclass(frozen=True)
class Verified:
    run: RunFacts
    prs: tuple[int, ...]
    skip: str | None


def enabled() -> bool:
    return os.environ.get("OFFICE_MAIL_INTAKE", "off").strip().lower() == "on"


async def _verify(http: httpx.AsyncClient, ci: CiMail) -> Verified:
    run = await ci_github.fetch_run(http, ci.repo, ci.run_id)
    skip = ci_rules.skip_reason(run, None)
    if skip:
        return Verified(run, run.pr_numbers, skip)
    newest = await ci_github.latest_on_branch(http, run)
    prs = run.pr_numbers
    if not prs and run.event == "push":
        prs = await ci_github.prs_of_commit(http, run.repo, run.head_sha)
    return Verified(run, prs, ci_rules.skip_reason(run, newest))


async def _route(s: AsyncSession, ci: CiMail, v: Verified, key: str,
                 now: datetime) -> tuple[str, list[str]]:
    text = ci_rules.summary(ci, v.run, v.prs)
    data = {"repo": v.run.repo, "run_id": v.run.run_id, "run_attempt": v.run.run_attempt,
            "head_sha": v.run.head_sha, "prs": list(v.prs), "jobs": list(ci.failed_jobs)}
    wanted = ci_rules.targets(v.run, v.prs)
    hits = [c.task_id for c in await repo.live_cards(s) if ci_rules.refers_to(c.refs, wanted)]
    touched: list[str] = []
    for task_id in hits[:MAX_CARDS]:
        row = await repo.lock_card(s, task_id)
        if row is None:
            continue
        holder = ci_rules.live_holder(row.lease_holder, row.lease_until, now)
        author = row.created_by if row.created_by != repo.AGENT else None
        await repo.mark_failure(s, row, key=key, text=text, data=data, to_agent=holder or author)
        touched.append(task_id)
    if touched:
        return "notified", touched
    row = await repo.open_card(
        s, task_id=ci_rules.task_id_for(v.run, v.prs), title=ci_rules.card_title(v.run, v.prs, ci),
        project=ci_rules.project_of(v.run.repo), refs=ci_rules.card_refs(v.run, v.prs),
        next_action=NEXT_ACTION, now=now)
    await repo.mark_failure(s, row, key=key, text=text, data=data, to_agent=None)
    return "card_opened", [row.task_id]


async def _record(mail: Mail, ci: CiMail, v: Verified) -> str:
    key, now = ci_rules.ci_key(v.run), utc_naive_now()
    async with get_session() as s:
        at = await repo.lock_cursor(s, CONSUMER)
        if at is not None and at >= mail.event_id:
            return "duplicate"
        if await repo.seen(s, key):
            decision, tasks = "duplicate", []
        elif v.skip:
            decision, tasks = "ignored", []
        else:
            decision, tasks = await _route(s, ci, v, key, now)
        if decision != "duplicate":
            await repo.add_item(s, key=key, kind="ci", event_id=mail.event_id,
                                source_key=mail.source_key, decision=decision, reason=v.skip,
                                task_ids=tasks, data={"run": v.run.url, "prs": list(v.prs)},
                                now=now)
        await repo.set_cursor(s, CONSUMER, mail.event_id, now)
    return decision


async def _advance(event_id: int) -> None:
    async with get_session() as s:
        await repo.set_cursor(s, CONSUMER, event_id, utc_naive_now())


async def _batch() -> list[Mail] | int:
    """Письма после курсора; число — курсора не было, он поставлен на это письмо."""
    async with get_session() as s:
        at = await repo.cursor(s, CONSUMER)
        if at is None:
            newest = await repo.newest_event_id(s)
            await repo.set_cursor(s, CONSUMER, newest, utc_naive_now())
            return newest
        rows = await repo.events_after(s, at, BATCH)
        return [Mail(r.id, f"gmail:{r.account}:{r.source_event_id}", r.metadata_,
                     r.content_text or "") for r in rows]


async def run_once(transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    if not enabled():
        return {"mode": "off"}
    batch = await _batch()
    if isinstance(batch, int):
        return {"mode": "on", "cursor_initialized": batch}
    done: dict[str, int] = {}
    async with ci_github.client(transport) as http:
        for mail in batch:
            ci = parse_ci_mail(mail.metadata, mail.text)
            if ci is None:
                await _advance(mail.event_id)
                continue
            try:
                verified = await _verify(http, ci)
            except GithubUnavailable as e:
                log.warning("office intake: GitHub unavailable, retry next pass: %s", e)
                done["stopped"] = mail.event_id
                break
            decision = await _record(mail, ci, verified)
            done[decision] = done.get(decision, 0) + 1
    return {"mode": "on", **done}
