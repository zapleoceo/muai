"""Проход приёма CI: письма после курсора → сверка с GitHub → событие карточки или новая карточка.

Включается `OFFICE_MAIL_INTAKE=on`; `dry` — сухой прогон: всё то же, но вместо события, побудки
и карточки только запись в журнал «что сделал бы». Первый проход ставит курсор на последнее письмо.
Границы доверия (`trust`), по порядку: ящик из `OFFICE_MAIL_ACCOUNTS` — фильтр прямо в SQL;
отправитель notifications@github.com; репозиторий из `OFFICE_MAIL_REPOS` — до любого запроса к
GitHub и поиска карточек, чужой репозиторий только пишется в журнал. В комнату идут только
факты API GitHub. Сверка — до транзакции; журнал, событие, побудка и
курсор — одной транзакцией на письмо. Исчерпан общий лимит GitHub — проход стоит; отдельный
прогон недоступен — `MAX_ATTEMPTS` попыток, затем письмо пропускается с отметкой в журнале.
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
from vera_shared.office.mail_intake import ci_github, ci_rules, trust
from vera_shared.office.mail_intake import repository as repo
from vera_shared.office.mail_intake.ci_github import GithubRateLimited, GithubUnavailable, RunFacts
from vera_shared.office.mail_intake.ci_mail import CiMail, parse_ci_mail
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
CONSUMER = "office-mail-ci"
BATCH = 20
MAX_CARDS = 5
MAX_ATTEMPTS = 3
NEXT_ACTION = "Разобрать падение CI по ссылке на прогон и починить."
_attempts: dict[int, int] = {}  # письмо → неудачные сверки; сбрасывается рестартом, не копится


@dataclass(frozen=True)
class Mail:
    event_id: int
    source_key: str
    metadata: dict[str, Any] | None
    text: str
    account: str | None = None


@dataclass(frozen=True)
class Verified:
    run: RunFacts
    prs: tuple[int, ...]
    skip: str | None
    jobs: tuple[str, ...] = ()


def mode() -> str:
    """off | on | dry; неизвестное значение — off."""
    value = os.environ.get("OFFICE_MAIL_INTAKE", "off").strip().lower()
    return value if value in ("on", "dry") else "off"


async def _verify(http: httpx.AsyncClient, ci: CiMail) -> Verified:
    run = await ci_github.fetch_run(http, ci.repo, ci.run_id)
    skip = ci_rules.skip_reason(run, None)
    if skip:
        return Verified(run, run.pr_numbers, skip)
    newest = await ci_github.latest_on_branch(http, run)
    skip = ci_rules.skip_reason(run, newest)
    if skip:
        return Verified(run, run.pr_numbers, skip)
    prs = run.pr_numbers
    if not prs and run.event == "push":
        prs = await ci_github.prs_of_commit(http, run.repo, run.head_sha)
    return Verified(run, prs, None, await ci_github.failed_jobs(http, run))


async def _route(s: AsyncSession, v: Verified, key: str, now: datetime, dry: bool,
                 ) -> tuple[str, list[str], str | None]:
    text = ci_rules.summary(v.run, v.prs, v.jobs)
    data = {"repo": v.run.repo, "run_id": v.run.run_id, "run_attempt": v.run.run_attempt,
            "head_sha": v.run.head_sha, "prs": list(v.prs), "jobs": list(v.jobs)}
    wanted = ci_rules.targets(v.run, v.prs)
    hits = [c.task_id for c in await repo.live_cards(s) if ci_rules.refers_to(c.refs, wanted)]
    if dry:
        return ("would_notify", hits[:MAX_CARDS], None) if hits else \
            ("would_open_card", [ci_rules.task_id_for(v.run, v.prs)], None)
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
        return "notified", touched, None
    row = await repo.open_card(
        s, task_id=ci_rules.task_id_for(v.run, v.prs), title=ci_rules.card_title(v.run, v.prs),
        project=ci_rules.project_of(v.run.repo), refs=ci_rules.card_refs(v.run, v.prs),
        next_action=NEXT_ACTION, now=now)
    await repo.mark_failure(s, row, key=key, text=text, data=data, to_agent=None)
    return "card_opened", [row.task_id], None


async def _record(mail: Mail, key: str, v: Verified | None, reason: str | None,
                  dry: bool = False) -> str:
    """v=None — прогон не сверяли (чужой репозиторий) или не смогли: журнал и сдвиг курсора."""
    now = utc_naive_now()
    async with get_session() as s:
        at = await repo.lock_cursor(s, CONSUMER)
        if at is not None and at >= mail.event_id:
            return "duplicate"
        if await repo.seen(s, key):
            decision, tasks = "duplicate", []
        elif v is None or v.skip:
            decision, tasks, reason = "ignored", [], reason or (v.skip if v else None)
        else:
            decision, tasks, reason = await _route(s, v, key, now, dry)
        if decision != "duplicate":
            await repo.add_item(s, key=key, kind="ci", event_id=mail.event_id,
                                source_key=mail.source_key, decision=decision, reason=reason,
                                task_ids=tasks, now=now,
                                data={"run": v.run.url, "prs": list(v.prs)} if v else None)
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
        rows = await repo.events_after(s, at, BATCH, trust.personal_accounts())
        return [Mail(r.id, f"gmail:{r.account}:{r.source_event_id}", r.metadata_,
                     r.content_text or "", r.account) for r in rows]


def _signal(mail: Mail) -> CiMail | None:
    """Только письмо GitHub в доверенном ящике (SQL уже отфильтровал, здесь — вторая проверка)."""
    if not trust.trusted_mailbox(mail.account):
        return None
    return parse_ci_mail(mail.metadata, mail.text)


async def run_once(transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    current = mode()
    if current == "off":
        return {"mode": "off"}
    batch = await _batch()
    if isinstance(batch, int):
        return {"mode": current, "cursor_initialized": batch}
    done: dict[str, int] = {}
    async with ci_github.client(transport) as http:
        for mail in batch:
            ci = _signal(mail)
            if ci is None:
                await _advance(mail.event_id)
                continue
            if ci.repo not in trust.office_repos():
                decision = await _record(mail, f"ci-repo:{ci.repo}:{ci.run_id}", None,
                                         "unknown_repo")
                done[decision] = done.get(decision, 0) + 1
                continue
            try:
                verified: Verified | None = await _verify(http, ci)
            except GithubRateLimited as e:
                log.warning("office mail intake: GitHub rate limit, retry next pass: %s", e)
                done["stopped"] = mail.event_id
                break
            except GithubUnavailable as e:
                tries = _attempts[mail.event_id] = _attempts.get(mail.event_id, 0) + 1
                log.warning("office mail intake: run %s/%s unavailable (%d/%d): %s",
                            ci.repo, ci.run_id, tries, MAX_ATTEMPTS, e)
                if tries < MAX_ATTEMPTS:
                    done["stopped"] = mail.event_id
                    break
                verified = None
            _attempts.pop(mail.event_id, None)
            key = f"ci-unverified:{ci.repo}:{ci.run_id}" if verified is None else \
                ci_rules.ci_key(verified.run)
            decision = await _record(mail, key, verified,
                                     "run_unavailable" if verified is None else None,
                                     dry=current == "dry")
            done[decision] = done.get(decision, 0) + 1
    return {"mode": current, **done}
